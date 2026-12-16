"""Bug-hunt mode (``mode["workflow"] == "hunt"``): agents attack the developer's existing code.

Same orchestrator, states and validation stack as the adversarial pipeline; what differs:

* GENERATE: the target (fixed candidate ``target``) is added; agents write black-box tests from the written
  specification only. Nobody writes an implementation.
* ATTACK: every agent attacks the target, seeing its source.
* ADJUDICATE: the full layered adjudication. Every accepted LLM test the target fails is cross-checked by an
  independent adjudication that does not see the test's expectation (the base pipeline only cross-checks
  tests that EVERY candidate fails; here there is one candidate, and its failures are the claims).
* EVALUATE: failing mandatory tests are re-run once on a fresh sandbox (flaky failures are not bugs); then
  the run ends, or, with ``mode["repair"]``, goes to REPAIR -> VERIFY (regression-checked; the best validated
  candidate is kept). The developer's file is never modified.

Findings are classified from the final state by ``ava.findings``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ava import evaluation as E
from ava.agents import calls
from ava.config import AppConfig, run_roles
from ava.execution import ExecLimits, Runner, run_and_judge
from ava.findings import TARGET_ID, Finding, classify
from ava.models import (BudgetState, Candidate, Evaluation, ExecResult, ExecStatus, Phase, ProbeOracle, RunState, RunStateName as S, TestCase,
                        TestInput, TestStatus, Trust)
from ava.stages import FatalRunError, gather
from ava.stages_loop import RunStages
from ava.target import Target
from ava.workflows import WorkflowStages


def new_hunt_state(run_id: str, target: Target, cfg: AppConfig, agents: list[str], repair: bool,
                   extra: dict[str, Any], mock_dir: Path) -> RunState:
    """A fresh run state for a bug hunt (shared by the CLI and the tests)."""
    roles = run_roles(agents, synthesizer=repair)
    mode = {"workflow": "hunt", "repair": repair, "budget_usd": cfg.max_cost_usd, **extra,
            "target_file": str(target.path), "target_line": target.line, "target_sha256": target.sha256,
            "target_source": target.source, "llm_roles": roles, "mock_dir": str(Path(mock_dir).resolve()),
            "requirement_sources": [s.provenance() for s in target.sources],
            "models": {r: f"{cfg.role(r).provider}:{cfg.role(r).model}" for r in roles}}
    return RunState(run_id=run_id, task_id=target.spec.task_id, task_dir=str(target.path.parent),
                    spec_versions=[target.spec], agents=list(agents), mode=mode,
                    budget=BudgetState(max_cost_usd=cfg.max_cost_usd, max_total_tokens=cfg.max_total_tokens))


class HuntStages(WorkflowStages):
    """Dispatches on ``mode["workflow"]``: ``hunt`` handled here, everything else by the parent classes."""

    @property
    def hunting(self) -> bool:
        return self.workflow == "hunt"

    def llm_roles(self) -> list[str]:
        if self.hunting:
            return run_roles(self.state.agents, synthesizer=bool(self.mode.get("repair")))
        return super().llm_roles()

    def target(self) -> Candidate:
        return self.state.candidate(TARGET_ID)

    # ------------------------------------------------------------------ GENERATE
    async def generate(self) -> S:
        if not self.hunting:
            return await super().generate()
        st, spec = self.state, self.state.spec
        if TARGET_ID not in self.cand_ids():
            self.add_candidate(Candidate(id=TARGET_ID, agent=TARGET_ID, round=0, spec_version=spec.version,
                                         code=str(self.mode["target_source"]), origin="target",
                                         approach="the developer's code under review"))
        await self._preflight()
        jobs, agents = [], []
        for agent in st.agents:
            if agent not in self._done("blackbox_done"):
                jobs.append(calls.blackbox(self.llm, agent, spec, st.iteration, hunt=True))
                agents.append(agent)
        for agent, (tests, ok) in zip(agents, await gather(*jobs), strict=True):
            self.log(f"{agent}: {self.add_tests(tests)} new black-box tests (from the written specification only)")
            self._done("blackbox_done").append(agent)
            if not ok:
                st.failed_steps.append(f"blackbox/{agent}")
        return S.ATTACK

    async def _preflight(self) -> None:
        """Import the target once in the sandbox before any LLM spending: a module that cannot load would make
        every test fail for a reason that has nothing to do with the function."""
        if self.mode.get("preflight_ok"):
            return
        runner = await self.get_runner()
        limits = ExecLimits(timeout_ms=self.cfg.timeout_ms, mem_mb=self.cfg.mem_mb,
                            recursion_limit=self.cfg.recursion_limit)
        probe = TestCase(author="ava", phase=Phase.USER, input=TestInput(),
                         oracle=ProbeOracle())
        (res,) = await run_and_judge(runner, self.target(), [probe], self.state.spec, 0, limits)
        if res.status == ExecStatus.INFRA_ERROR:
            raise FatalRunError(f"sandbox could not run the target: {res.note}")
        if "candidate failed to load" in (res.note or ""):
            raise FatalRunError(f"the target module could not be imported in the sandbox ({res.exception_type}: "
                                f"{res.message}). Bug-hunt mode needs a self-contained module that imports only "
                                "the Python standard library and does no I/O at import time.")
        self.mode["preflight_ok"] = True
        self.log(f"target imports cleanly in the sandbox ({runner.name})")

    # ------------------------------------------------------------------ ATTACK
    async def attack(self) -> S:
        if not self.hunting:
            return await super().attack()
        st, jobs, agents = self.state, [], []
        for agent in st.agents:
            if agent not in self._done("attack_done"):
                jobs.append(calls.attack(self.llm, agent, st.spec, [self.target()], Phase.ATTACK, st.iteration,
                                         hunt=True))
                agents.append(agent)
        for agent, (tests, mapping, ok) in zip(agents, await gather(*jobs), strict=True):
            st.attack_labels[f"attack/{agent}"] = mapping
            self.log(f"{agent}: {self.add_tests(tests)} new attack tests against the target")
            self._done("attack_done").append(agent)
            if not ok:
                st.failed_steps.append(f"attack/{agent}")
        return S.EXECUTE

    # ------------------------------------------------------------------ ADJUDICATE (full stack, not the baselines')
    async def adjudicate(self) -> S:
        if not self.hunting:
            return await super().adjudicate()
        return await RunStages.adjudicate(self)

    def crosscheck_targets(self) -> list[TestCase]:
        if not self.hunting:
            return super().crosscheck_targets()
        idx = self.idx()
        return [t for t in self.state.tests if t.status == TestStatus.ACCEPTED and t.trust == Trust.LLM_ADJUDICATED
                and not t.is_probe and not t.crosschecked and E.all_fail(t.id, [TARGET_ID], idx)]

    @property
    def grounded_adjudication(self) -> bool:  # type: ignore[override]
        return self.hunting

    @property
    def crosscheck_flags(self) -> tuple[str, str]:  # type: ignore[override]
        if self.hunting:
            return ("claim: the target fails this test (independent cross-check)", "independent cross-check agreed")
        return ("disputed: failed every candidate", "possible shared bug")

    async def _probes(self) -> bool:
        if self.hunting and len(self.cand_ids()) == 1:
            idx = self.idx()
            for p in self.state.tests:
                if p.is_probe and p.status == TestStatus.ACCEPTED and not p.probe_outcome:
                    groups = E.probe_outputs(p.id, [TARGET_ID], idx)
                    if groups:
                        p.probe_outcome = f"observed: {next(iter(groups))} (no expected value; not evaluated)"
            return False
        return await super()._probes()

    # ------------------------------------------------------------------ after a clarification
    async def repair_candidates(self) -> S:
        if not self.hunting:
            return await super().repair_candidates()
        return S.EXECUTE  # nobody wrote an implementation; the target is never rewritten here

    # ------------------------------------------------------------------ EVALUATE
    async def evaluate(self) -> S:
        if not self.hunting:
            return await super().evaluate()
        st = self.state
        self.ensure_suite()
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()):
            return S.EXECUTE
        rejected = {r.candidate_id for r in st.rejected_regressions}
        evals = self.evaluate_all()
        ranked = E.rank([e for e in evals if e.candidate_id not in rejected] or evals, st.best_candidate_id)
        if st.best_candidate_id != ranked[0].candidate_id:
            st.best_candidate_id = ranked[0].candidate_id
            if st.best_candidate_id != TARGET_ID:
                self.log(f"best validated version: {st.best_candidate_id}")
        target_ev = next(e for e in evals if e.candidate_id == TARGET_ID)
        await self._recheck(target_ev.failed)
        best = ranked[0]
        if self.mode.get("repair") and (best.failed or best.missing):
            role = self.cfg.synthesizer
            if st.iteration < self.cfg.max_repair_iterations:
                if self.llm.budget.fits(role.model, 6000, role.max_tokens):
                    return S.REPAIR
                self.log("repair skipped: the remaining budget cannot cover a repair call")
        return S.DONE_WITH_FAILURES if target_ev.failed or target_ev.missing else S.DONE

    async def _recheck(self, failed: list[str]) -> None:
        """Re-run each failing test on the target once more in a fresh sandbox; a different outcome = flaky."""
        done: dict[str, Any] = self.mode.setdefault("recheck", {})
        todo = [t for t in self.state.all_tests() if t.id in failed and t.id not in done]
        if not todo:
            return
        idx = self.idx()
        runner = await self.get_runner()
        limits = ExecLimits.for_spec(self.state.spec, timeout_ms=self.cfg.timeout_ms, mem_mb=self.cfg.mem_mb,
                                     recursion_limit=self.cfg.recursion_limit)
        again = await run_and_judge(runner, self.target(), todo, self.state.spec, 0, limits)
        for t, r2 in zip(todo, again, strict=True):
            r1 = idx[(TARGET_ID, t.id)]
            if r2.status == ExecStatus.INFRA_ERROR:
                done[t.id] = "not rechecked: sandbox error"
            elif (r1.status, r1.exception_type, r1.raw_output_repr) == (r2.status, r2.exception_type,
                                                                       r2.raw_output_repr):
                done[t.id] = "reproduced"
            else:
                done[t.id] = (f"flaky: first {r1.status.value} {r1.raw_output_repr}, then {r2.status.value} "
                              f"{r2.raw_output_repr}")[:300]
        flaky = sum(1 for t in todo if done[t.id].startswith("flaky"))
        self.log(f"re-ran {len(todo)} failing test(s) on the target: {len(todo) - flaky} reproduced, {flaky} flaky")

    # ------------------------------------------------------------------ VERIFY
    def replacement_rule(self, new: Evaluation, best: Optional[Evaluation]) -> tuple[bool, list[str], str]:
        """A repair must FIX something, not merely avoid regressions: it has to pass at least one mandatory
        test that the version it repairs fails (and still regress nothing)."""
        replace, regressed, reason = super().replacement_rule(new, best)
        if not self.hunting or not replace or best is None:
            return replace, regressed, reason
        fixed = [t for t in best.failed + best.missing if t in new.passed]
        if not fixed:
            return False, [], f"fixes none of the {len(best.failed)} failing test(s) of {best.candidate_id}"
        return True, [], f"fixes {len(fixed)} of {len(best.failed)} failing test(s), no regressions"

    # ------------------------------------------------------------------ after VERIFY
    async def verify_attack(self) -> S:
        if not self.hunting:
            return await super().verify_attack()
        return S.EXECUTE  # MVP: a repair is revalidated by re-execution only (no second attack round)


# --------------------------------------------------------------------------- sandboxed reproduction

REPRO_CATEGORIES = ("confirmed_bug", "potential_bug", "performance_concern")


async def reproduce(state: RunState, code: str, runner: Runner, cfg: AppConfig,
                    categories: tuple[str, ...] = REPRO_CATEGORIES) -> list[tuple[Finding, ExecResult]]:
    """Re-run the tests behind a hunt's findings against ``code`` (e.g. the file as it is now, after a fix) in
    the given runner. Nothing is written to the run; the judge is the same as during the hunt."""
    found = [f for f in classify(state) if f.category in categories]
    if not found:
        return []
    tests = {t.id: t for t in state.all_tests()}
    cand = Candidate(id="repro", agent="developer", round=0, spec_version=state.spec.version, code=code,
                     origin="target")
    limits = ExecLimits.for_spec(state.spec, timeout_ms=cfg.timeout_ms, mem_mb=cfg.mem_mb,
                                 recursion_limit=cfg.recursion_limit)
    results = await run_and_judge(runner, cand, [tests[f.test_id] for f in found], state.spec, 0, limits)
    return list(zip(found, results, strict=True))
