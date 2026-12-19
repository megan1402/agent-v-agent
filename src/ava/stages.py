"""State handlers. Each returns the NAME of the next state; only orchestrator.py applies transitions.

Handlers are idempotent so that a run can resume from state.json after a crash or Ctrl-C.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Optional

from ava import adjudication as A
from ava import evaluation as E
from ava.agents import calls
from ava.config import AppConfig, run_roles
from ava.execution import ExecLimits, Runner, run_and_judge
from ava.llm import LLM
from ava.models import (Candidate, Clarification, Evaluation, ExecStatus, Phase, RunState, RunStateName as S,
                        TestCase, TestStatus, TestSuite, Trust)
from ava.store import RunStore


# prefix of TestCase.unresolved_reason when adjudication produced no verdict (infrastructure, not ambiguity)
NO_VERDICT = "no verdict: "


class FatalRunError(Exception):
    """The run cannot continue (infra failure, too few candidates...)."""


async def gather(*aws: Awaitable[Any]) -> list[Any]:
    """Like asyncio.gather, but if one task fails (e.g. budget exceeded) the others are cancelled, so no
    orphaned LLM call keeps spending after the stage has failed."""
    tasks = [asyncio.ensure_future(a) for a in aws]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class Stages:
    """Stage handlers over one RunState."""

    def __init__(self, state: RunState, store: RunStore, cfg: AppConfig, llm: LLM,
                 runner: Callable[[], Awaitable[Runner]], interactive: bool,
                 log: Callable[[str], None]) -> None:
        self.state, self.store, self.cfg, self.llm = state, store, cfg, llm
        self.get_runner, self.interactive, self.log = runner, interactive, log

    # ------------------------------------------------------------------ helpers
    @property

    def mode(self) -> dict[str, Any]:
        return self.state.mode

    def _done(self, key: str) -> list[Any]:
        return self.mode.setdefault(key, [])

    def latest(self, agent: str) -> Optional[Candidate]:
        mine = [c for c in self.state.candidates if c.agent == agent]
        return mine[-1] if mine else None

    def add_candidate(self, cand: Candidate) -> None:
        self.state.candidates.append(cand)
        self.store.save_candidate(cand)

    def add_tests(self, tests: list[TestCase]) -> int:
        spec = self.state.spec
        prepared = [A.prepare_generated(t, spec) for t in tests]
        added = E.dedup(self.state.all_tests(), prepared)
        for t in added:
            adj = A.deterministic(t, spec)
            if adj is not None:
                A.apply(t, adj, Trust.DETERMINISTIC)
            self.state.tests.append(t)
        return len(added)

    def idx(self) -> E.ResultIndex:
        return E.index_results(self.state.results)

    def cand_ids(self) -> list[str]:
        return [c.id for c in self.state.candidates]

    def best_eval(self) -> Optional[Evaluation]:
        suite = self.state.suite
        for ev in reversed(self.state.evaluations):
            if suite and ev.candidate_id == self.state.best_candidate_id and ev.suite_version == suite.version:
                return ev
        return None

    async def execute_pending(self, only: Optional[list[str]] = None) -> None:
        idx = self.idx()
        pairs = E.pending_pairs(only or self.cand_ids(), self.state.all_tests(), idx)
        if not pairs:
            return
        runner = await self.get_runner()
        limits = ExecLimits.for_spec(self.state.spec, timeout_ms=self.cfg.timeout_ms, mem_mb=self.cfg.mem_mb,
                                     recursion_limit=self.cfg.recursion_limit)
        sem = asyncio.Semaphore(self.cfg.concurrency)
        suite_v = self.state.suite.version if self.state.suite else 0

        async def one(cid: str, tests: list[TestCase]) -> list[Any]:
            async with sem:
                return await run_and_judge(runner, self.state.candidate(cid), tests, self.state.spec, suite_v,
                                           limits, capture_dir=self.store.capture_dir)

        batches = await gather(*(one(c, ts) for c, ts in pairs.items()))
        flat = [r for b in batches for r in b]
        self.state.results.extend(flat)
        self.store.append_results(flat)
        infra = [r for r in flat if r.status == ExecStatus.INFRA_ERROR]
        self.log(f"executed {len(flat)} test runs on {len(pairs)} candidate(s) via {runner.name}")
        if infra:
            raise FatalRunError(f"execution infrastructure failed after retry: {infra[0].note}")

    # ------------------------------------------------------------------ handlers

    def llm_roles(self) -> list[str]:
        """Roles this run may call (validated at INTAKE)."""
        return run_roles(self.state.agents)

    async def intake(self) -> S:
        self.store.save_spec(self.state.spec)
        roles = self.llm_roles()
        validated = set(self._done("validated_models"))
        todo: dict[str, str] = {}  # provider:model -> first role using it
        for name in roles:
            role = self.cfg.role(name)
            key = f"{role.provider}:{role.model}"
            if role.provider != "mock" and key not in validated and key not in todo:
                todo[key] = name
        if todo:
            self.log(f"checking {len(todo)} model(s) with one tiny call each: {', '.join(todo)}")

            async def check(key: str, name: str) -> None:
                start = time.monotonic()
                await self.llm.validate_model(name)
                self._done("validated_models").append(key)
                self.log(f"{key} answered in {time.monotonic() - start:.1f}s")

            await asyncio.gather(*(check(k, n) for k, n in todo.items()))
        return S.GENERATE

    async def generate(self) -> S:
        spec, jobs, kinds = self.state.spec, [], []
        for agent in self.state.agents:
            if self.latest(agent) is None and agent not in self._done("solve_failed"):
                jobs.append(calls.solve(self.llm, agent, spec, f"{agent}-r0", 0))
                kinds.append(("solve", agent))
            if agent not in self._done("blackbox_done"):
                jobs.append(calls.blackbox(self.llm, agent, spec, self.state.iteration))
                kinds.append(("blackbox", agent))
        for (kind, agent), res in zip(kinds, await gather(*jobs), strict=True):
            if kind == "solve":
                if res is None:
                    self._done("solve_failed").append(agent)
                    self.state.failed_steps.append(f"solve/{agent}")
                else:
                    self.add_candidate(res)
            else:
                tests, ok = res
                self.log(f"{agent}: {self.add_tests(tests)} new black-box tests")
                self._done("blackbox_done").append(agent)
                if not ok:
                    self.state.failed_steps.append(f"blackbox/{agent}")
        if len(self.state.candidates) < 2:
            raise FatalRunError(f"only {len(self.state.candidates)} candidate(s) were produced; at least 2 needed")
        return S.ATTACK

    async def attack(self) -> S:
        jobs, agents = [], []
        for agent in self.state.agents:
            if agent in self._done("attack_done"):
                continue
            others = [c for a in self.state.agents if a != agent and (c := self.latest(a)) is not None]
            if others:
                jobs.append(calls.attack(self.llm, agent, self.state.spec, others, Phase.ATTACK, self.state.iteration))
                agents.append(agent)
        for agent, (tests, mapping, ok) in zip(agents, await gather(*jobs), strict=True):
            self.state.attack_labels[f"attack/{agent}"] = mapping
            self.log(f"{agent}: {self.add_tests(tests)} new attack tests")
            self._done("attack_done").append(agent)
            if not ok:
                self.state.failed_steps.append(f"attack/{agent}")
        return S.EXECUTE

    async def execute(self) -> S:
        await self.execute_pending()
        return S.ADJUDICATE

    async def adjudicate(self) -> S:
        """Adjudicate, then version the suite: a new suite version whenever the accepted tests changed."""
        nxt = await self._adjudicate()
        self.ensure_suite()
        return nxt

    async def _adjudicate(self) -> S:
        st, spec = self.state, self.state.spec
        if spec.version not in self._done("conflicts_checked"):
            for q in await A.spec_conflicts(self.llm, spec):
                self.mode.setdefault("pending_conflicts", []).append(q.model_dump())
            self._done("conflicts_checked").append(spec.version)
        pending = [t for t in st.tests if t.status == TestStatus.PENDING]
        for t in pending:
            adj = A.deterministic(t, spec)
            if adj is not None:
                A.apply(t, adj, Trust.DETERMINISTIC)
            elif t.is_probe:
                A.apply(t, A._det("accepted", "probe: input passed deterministic checks; no oracle", spec),
                        Trust.DETERMINISTIC)
        to_llm = [t for t in st.tests if t.status == TestStatus.PENDING]
        if to_llm:
            missing: dict[str, str] = {}
            verdicts = await A.llm_adjudicate(self.llm, spec, to_llm, self.cfg.llm_batch_size,
                                              seed=f"{st.run_id}-{spec.version}-{len(st.tests)}",
                                              grounded=self.grounded_adjudication, missing=missing)
            for t in to_llm:
                adj = verdicts.get(t.id)
                if adj is not None:
                    A.apply(t, adj, Trust.LLM_ADJUDICATED)
                    continue
                # no verdict is an infrastructure outcome, not a judgement on the test: never "ambiguous"
                reason = missing.get(t.id, "the adjudicator returned no verdict")
                t.status = TestStatus.UNRESOLVED
                t.unresolved_reason = f"{NO_VERDICT}{reason}"
                t.flags.append(t.unresolved_reason)
            self.log(f"adjudicated {len(to_llm)} test(s): {E.status_counts(to_llm)}"
                     + (f"; {len(missing)} got no verdict ({next(iter(missing.values()))[:120]})" if missing else ""))
        if not st.pending_repair:
            if await self._probes() or await self._crosscheck():
                return S.EXECUTE
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()) and not st.pending_repair:
            return S.EXECUTE
        ambiguous = [t for t in st.tests if t.status == TestStatus.AMBIGUOUS]
        conflicts = [Clarification(**q) for q in self.mode.pop("pending_conflicts", [])]
        if ambiguous or conflicts:
            if self.interactive:
                batch = A.consolidate(ambiguous, conflicts, spec.version)
                offset = len(st.clarifications)
                for i, q in enumerate(batch, 1):
                    q.id = f"q{offset + i}"
                st.clarifications.extend(batch)
                self.mode["open_questions"] = [q.id for q in batch]
                return S.AWAITING_CLARIFICATION
            for t in ambiguous:
                t.status = TestStatus.UNRESOLVED
                t.flags.append("excluded: ambiguous (non-interactive run)")
                why = (t.adjudication.reasoning if t.adjudication else "") or "no reason given"
                t.unresolved_reason = f"ambiguous: the specification does not settle the expected result ({why[:300]})"
            for q in A.consolidate([], conflicts, spec.version):
                q.id = f"q{len(st.clarifications) + 1}"
                st.clarifications.append(q)
        if st.pending_repair:
            st.pending_repair = False
            return S.REPAIR_CANDIDATES
        return S.EVALUATE

    async def _probes(self) -> bool:
        st, idx, cids = self.state, self.idx(), self.cand_ids()
        todo = []
        for p in st.tests:
            if not p.is_probe or p.status != TestStatus.ACCEPTED or p.probe_outcome:
                continue
            groups = E.probe_outputs(p.id, cids, idx)
            if sum(len(v) for v in groups.values()) < len(cids):
                continue
            if len(groups) <= 1:
                p.probe_outcome = f"unverified agreement: {next(iter(groups), '?')} (not evidence of correctness)"
            else:
                todo.append((p, list(groups)))
        added = False
        for probe, derived, adj in await A.investigate(self.llm, st.spec, todo, st.iteration):
            if derived is not None:
                derived = A.prepare_generated(derived, st.spec)
                is_new = bool(self.add_tests([derived]))
                d = next(t for t in st.all_tests() if t.id == derived.id)
                if is_new and d.status == TestStatus.PENDING:
                    A.apply(d, adj, Trust.LLM_ADJUDICATED)
                probe.probe_outcome = f"disagreement investigated -> test {d.id} ({d.status.value})"
                added = added or is_new
            elif adj.verdict == "ambiguous":
                probe.probe_outcome = "disagreement: spec does not settle it (question for the user)"
                A.apply(probe, adj)
            else:
                probe.probe_outcome = "disagreement: unresolved"
                probe.status = TestStatus.UNRESOLVED
                probe.unresolved_reason = (f"probe: implementations disagree and the investigation did not settle it "
                                           f"({adj.reasoning[:200]})")
        return added

    def crosscheck_targets(self) -> list[TestCase]:
        """Accepted LLM-adjudicated tests that get a second, independent adjudication: here, the ones every
        candidate fails (a test nobody passes is as likely to be wrong as all the candidates)."""
        st, idx, cids = self.state, self.idx(), self.cand_ids()
        return [t for t in st.tests if t.status == TestStatus.ACCEPTED and t.trust == Trust.LLM_ADJUDICATED
                and not t.is_probe and not t.crosschecked and len(cids) >= 2 and E.all_fail(t.id, cids, idx)]

    crosscheck_flags = ("disputed: failed every candidate", "possible shared bug")
    grounded_adjudication = False  # ask the adjudicator HOW each requirement follows from the spec (bug hunts)

    async def _crosscheck(self) -> bool:
        st = self.state
        disputed = self.crosscheck_targets()
        why, agreed = self.crosscheck_flags
        for t in disputed:
            t.status = TestStatus.DISPUTED
            t.flags.append(why)
            t.crosschecked = True
        for tid, (agree, adj) in (await A.crosscheck(self.llm, st.spec, disputed)).items():
            t = st.test(tid)
            A.apply(t, adj)
            if agree:
                t.flags.append(agreed)
        if disputed:
            self.log(f"cross-checked {len(disputed)} test(s) with an independent adjudication")
        return False

    def ensure_suite(self) -> TestSuite:
        st = self.state
        ids = E.mandatory_ids(st.spec.trusted_tests, st.tests)
        if E.needs_new_suite(st.suite, ids, st.spec.version):
            suite = TestSuite(version=len(st.suite_versions) + 1, spec_version=st.spec.version, test_ids=ids)
            st.suite_versions.append(suite)
            self.store.save_suite(suite)
            self.log(f"new suite version v{suite.version} ({len(ids)} mandatory tests, spec v{st.spec.version})")
        return st.suite  # type: ignore[return-value]
