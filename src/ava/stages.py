"""State handlers. Each returns the NAME of the next state; only orchestrator.py applies transitions.

Handlers are idempotent so that a run can resume from state.json after a crash or Ctrl-C.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Optional

from ava import adjudication as A
from ava import evaluation as E
from ava.agents import calls
from ava.agents.prompts import oracle_text
from ava.config import AppConfig
from ava.execution import ExecLimits, Runner, run_and_judge
from ava.llm import LLM
from ava.models import (Adjudication, Candidate, Clarification, Evaluation, ExecStatus, Phase, RejectedRegression,
                        RunState, RunStateName as S, TestCase, TestStatus, TestSuite, Trust)
from ava.store import RunStore
from ava.synthesis import confirm_root_causes, replacement_decision, synthesize, verify_repair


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
    async def intake(self) -> S:
        self.store.save_spec(self.state.spec)
        roles = [*self.state.agents, "adjudicator", "synthesizer"]
        validated = set(self._done("validated_models"))
        for name in roles:
            role = self.cfg.role(name)
            if role.provider != "mock" and f"{role.provider}:{role.model}" not in validated:
                await self.llm.validate_model(name)
                self._done("validated_models").append(f"{role.provider}:{role.model}")
                validated.add(f"{role.provider}:{role.model}")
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
            verdicts = await A.llm_adjudicate(self.llm, spec, to_llm, self.cfg.llm_batch_size,
                                              seed=f"{st.run_id}-{spec.version}-{len(st.tests)}")
            for t in to_llm:
                adj = verdicts.get(t.id) or Adjudication(
                    verdict="ambiguous", confidence="low", reasoning="adjudicator returned no verdict",
                    adjudicator_model=self.cfg.adjudicator.model, spec_version=spec.version)
                A.apply(t, adj, Trust.LLM_ADJUDICATED)
            self.log(f"adjudicated {len(to_llm)} test(s): {E.status_counts(to_llm)}")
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
        return added

    async def _crosscheck(self) -> bool:
        st, idx, cids = self.state, self.idx(), self.cand_ids()
        disputed = [t for t in st.tests if t.status == TestStatus.ACCEPTED and t.trust == Trust.LLM_ADJUDICATED
                    and not t.is_probe and not t.crosschecked and len(cids) >= 2 and E.all_fail(t.id, cids, idx)]
        for t in disputed:
            t.status = TestStatus.DISPUTED
            t.flags.append("disputed: failed every candidate")
            t.crosschecked = True
        for tid, (agree, adj) in (await A.crosscheck(self.llm, st.spec, disputed)).items():
            t = st.test(tid)
            A.apply(t, adj)
            if agree:
                t.flags.append("possible shared bug")
        if disputed:
            self.log(f"cross-checked {len(disputed)} disputed test(s)")
        return False

    async def revise_spec(self) -> S:
        st = self.state
        old = st.spec
        answered = [q for q in st.clarifications if q.id in self.mode.get("open_questions", []) and q.answer]
        new = old.model_copy(deep=True)
        new.version = old.version + 1
        for q in answered:
            q.spec_version_to = new.version
            if q.kind == "spec_conflict" and q.options and q.answer == q.options[-1] and "dropped" in q.answer:
                new.trusted_tests = [t for t in new.trusted_tests if t.id not in q.affects_test_ids]
            new.clarifications.append(q.model_copy())
        st.spec_versions.append(new)
        self.store.save_spec(new)
        for t in st.tests:  # re-adjudicate every non-user test under the new spec
            t.status, t.crosschecked, t.probe_outcome = TestStatus.PENDING, False, None
        self.mode["open_questions"] = []
        st.pending_repair = True
        return S.ADJUDICATE

    async def repair_candidates(self) -> S:
        st, idx = self.state, self.idx()
        ids = E.mandatory_ids(st.spec.trusted_tests, st.tests)
        tests = {t.id: t for t in st.all_tests()}
        jobs, agents = [], []
        for agent in st.agents:
            cand = self.latest(agent)
            key = f"{agent}@spec{st.spec.version}"
            if cand is None or key in self._done("repaired"):
                continue
            fails = [{"args": tests[t].input.args, "kwargs": tests[t].input.kwargs, "expected":
                      oracle_text(tests[t].oracle), "observed": r.status.value}
                     for t in ids if (r := idx.get((cand.id, t))) and r.status != ExecStatus.PASSED]
            reason = ("The specification was revised (see Clarifications). Update your implementation if needed.")
            jobs.append(calls.repair_own(self.llm, agent, st.spec, cand, fails, f"{agent}-r{cand.round + 1}", reason))
            agents.append((agent, key))
        for (agent, key), cand in zip(agents, await gather(*jobs), strict=True):
            self._done("repaired").append(key)
            if cand is not None:
                self.add_candidate(cand)
                self.log(f"{agent}: repaired -> {cand.id}")
        return S.EXECUTE

    def ensure_suite(self) -> TestSuite:
        st = self.state
        ids = E.mandatory_ids(st.spec.trusted_tests, st.tests)
        if E.needs_new_suite(st.suite, ids, st.spec.version):
            suite = TestSuite(version=len(st.suite_versions) + 1, spec_version=st.spec.version, test_ids=ids)
            st.suite_versions.append(suite)
            self.store.save_suite(suite)
            self.log(f"new suite version v{suite.version} ({len(ids)} mandatory tests, spec v{st.spec.version})")
        return st.suite  # type: ignore[return-value]

    def evaluate_all(self) -> list[Evaluation]:
        st = self.state
        suite = self.ensure_suite()
        trusted = {t.id for t in st.spec.trusted_tests}
        idx = self.idx()
        evals = [E.evaluate(c.id, suite, trusted, idx) for c in st.candidates]
        st.evaluations = [e for e in st.evaluations if e.suite_version != suite.version] + evals
        return evals

    async def evaluate(self) -> S:
        st = self.state
        self.ensure_suite()
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()):
            return S.EXECUTE
        rejected = {r.candidate_id for r in st.rejected_regressions}
        evals = self.evaluate_all()
        ranked = E.rank([e for e in evals if e.candidate_id not in rejected] or evals, st.best_candidate_id)
        prev, st.best_candidate_id = st.best_candidate_id, ranked[0].candidate_id
        if prev != st.best_candidate_id:
            self.log(f"best candidate: {st.best_candidate_id} (suite v{st.suite.version})")  # type: ignore[union-attr]
        if st.phase_context == "initial":
            return S.SYNTHESIZE
        best = ranked[0]
        if not best.failed and not best.missing:
            return S.DONE
        role = self.cfg.synthesizer
        if st.iteration < self.cfg.max_repair_iterations and self.llm.budget.fits(role.model, 6000, role.max_tokens):
            return S.REPAIR
        if st.iteration < self.cfg.max_repair_iterations:
            return S.BUDGET_EXHAUSTED
        return S.DONE_WITH_FAILURES

    async def synthesize(self) -> S:
        st = self.state
        cid = f"synth-{st.iteration}"
        if cid not in self.cand_ids() and st.iteration not in self._done("synthesized"):
            suite = self.ensure_suite()
            evals = {e.candidate_id: e for e in st.evaluations if e.suite_version == suite.version}
            order = E.rank(list(evals.values()), st.best_candidate_id)
            ranked = [st.candidate(e.candidate_id) for e in order][:4]
            cand, decision = await synthesize(self.llm, st.spec, ranked, evals, suite.test_ids,
                                              {t.id: t for t in st.all_tests()}, self.idx(), cid, st.iteration)
            decision["suite_version"] = suite.version
            st.synthesis_decisions.append(decision)
            self._done("synthesized").append(st.iteration)
            if cand is not None:
                self.add_candidate(cand)
                st.pending_verify.append(cand.id)
        return S.VERIFY

    async def verify(self) -> S:
        st = self.state
        st.phase_context = "verify"
        if st.pending_verify:
            await self.execute_pending(only=list(st.pending_verify))
            suite = self.ensure_suite()
            self.evaluate_all()
            best = self.best_eval()
            idx = self.idx()
            for cid in st.pending_verify:
                new = next(e for e in st.evaluations if e.candidate_id == cid and e.suite_version == suite.version)
                confirm_root_causes(st.candidate(cid), idx)
                replace, regressed, reason = replacement_decision(new, best)
                if replace:
                    st.best_candidate_id = cid
                    self.log(f"VERIFY: {cid} replaces the best ({reason})")
                else:
                    st.rejected_regressions.append(RejectedRegression(
                        candidate_id=cid, against_best=st.best_candidate_id or "", spec_version=suite.spec_version,
                        suite_version=suite.version, regressed_tests=regressed, reason=reason))
                    self.log(f"VERIFY: {cid} rejected ({reason})")
            st.pending_verify = []
        return S.VERIFY_ATTACK

    async def verify_attack(self) -> S:
        st = self.state
        best = st.candidate(st.best_candidate_id)  # type: ignore[arg-type]
        jobs, agents = [], []
        for agent in st.agents:
            key = f"{agent}@{st.iteration}"
            if key not in self._done("verify_attacked"):
                jobs.append(calls.attack(self.llm, agent, st.spec, [best], Phase.VERIFICATION, st.iteration,
                                         stage="verify_attack"))
                agents.append((agent, key))
        for (agent, key), (tests, mapping, ok) in zip(agents, await gather(*jobs), strict=True):
            st.attack_labels[f"verify_attack/{agent}/{st.iteration}"] = mapping
            self.log(f"{agent}: {self.add_tests(tests)} new verification tests against {best.id}")
            self._done("verify_attacked").append(key)
            if not ok:
                st.failed_steps.append(f"verify_attack/{agent}")
        st.verify_attacks_done += 1
        return S.EXECUTE

    async def repair(self) -> S:
        st = self.state
        st.iteration += 1
        suite = self.ensure_suite()
        best = st.candidate(st.best_candidate_id)  # type: ignore[arg-type]
        cand = await verify_repair(self.llm, st.spec, best, suite.test_ids, {t.id: t for t in st.all_tests()},
                                   self.idx(), f"repair-{st.iteration}", st.iteration)
        if cand is None:
            self.log("REPAIR: synthesizer produced no change")
            return S.DONE_WITH_FAILURES
        self.add_candidate(cand)
        st.pending_verify.append(cand.id)
        return S.VERIFY
