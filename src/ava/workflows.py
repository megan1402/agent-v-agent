"""Benchmark workflows as modes of the same orchestrator (section 12).

``RunState.mode["workflow"]`` selects one; the adversarial pipeline is the default. The baselines reuse
the same states, providers, runner and evaluation, and differ only in what the handlers below do:

============  ==============================================================================
single        B1: one agent, exactly ONE solve call, then execution of the task's own trusted tests.
self_repair   B2: one agent writes code and its own tests, repairs on its own failures (<= max_repair_iterations).
multi_select  B3: several agents solve independently and write tests; best candidate selected. No attack.
sample        C1: one agent, repeated independent samples + selection until the token target.
self_repair_budget  C2: one agent, iterative self-testing and repair until the token target.
multi_sample  C3: several agents, repeated independent samples + selection until the token target.
adversarial   B4 / C4: the full pipeline.
============  ==============================================================================

Baseline tests are accepted WITHOUT an adjudicator (only the deterministic layer runs): trust level
``self_accepted``. Probes are ignored. No clarifications are asked.
"""

from __future__ import annotations

from ava import adjudication as A
from ava import evaluation as E
from ava.agents import calls
from ava.agents.prompts import oracle_text
from ava.models import ExecStatus, RunStateName as S, TestStatus, Trust
from ava.stages import FatalRunError, gather
from ava.stages_loop import RunStages

SINGLE_AGENT = {"single", "self_repair", "sample", "self_repair_budget"}
BUDGETED = {"sample", "self_repair_budget", "multi_sample"}
WORKFLOWS = SINGLE_AGENT | {"multi_select", "multi_sample", "adversarial"}
MAX_ROUNDS = 40  # safety cap for the budget-controlled loops


class WorkflowStages(RunStages):
    """Dispatches generate/adjudicate/evaluate/repair_candidates on the run's workflow."""

    @property
    def workflow(self) -> str:
        return str(self.mode.get("workflow", "adversarial"))

    @property
    def round(self) -> int:
        return int(self.mode.get("round", 0))

    # ------------------------------------------------------------------ GENERATE
    async def generate(self) -> S:
        if self.workflow == "adversarial":
            return await super().generate()
        st, spec, r = self.state, self.state.spec, self.round
        jobs, kinds = [], []
        new_samples = r == 0 or self.workflow in ("sample", "multi_sample")
        for agent in st.agents:
            cid = f"{agent}-r{r}"
            if new_samples and cid not in self.cand_ids() and f"{agent}#{r}" not in self._done("solve_failed"):
                jobs.append(calls.solve(self.llm, agent, spec, cid, r, meta={"iteration": r}))
                kinds.append(("solve", agent))
            wants_tests = self.workflow != "single" and (r == 0 or self.workflow == "self_repair_budget")
            if wants_tests and f"{agent}#{r}" not in self._done("blackbox_done"):
                jobs.append(calls.blackbox(self.llm, agent, spec, r, meta={"iteration": r}))
                kinds.append(("blackbox", agent))
        for (kind, agent), res in zip(kinds, await gather(*jobs), strict=True):
            if kind == "solve":
                if res is None:
                    self._done("solve_failed").append(f"{agent}#{r}")
                    st.failed_steps.append(f"solve/{agent}/{r}")
                else:
                    self.add_candidate(res)
            else:
                tests, ok = res
                self.log(f"{agent}: {self.add_tests(tests)} new self-written tests")
                self._done("blackbox_done").append(f"{agent}#{r}")
                if not ok:
                    st.failed_steps.append(f"blackbox/{agent}/{r}")
        if not st.candidates:
            raise FatalRunError("no candidate was produced")
        return S.EXECUTE

    # ------------------------------------------------------------------ ADJUDICATE (deterministic only)
    async def adjudicate(self) -> S:
        if self.workflow == "adversarial":
            return await super().adjudicate()
        st = self.state
        for t in st.tests:
            if t.status != TestStatus.PENDING:
                continue
            adj = A.deterministic(t, st.spec)
            if adj is not None:
                A.apply(t, adj, Trust.DETERMINISTIC)
            elif t.is_probe:
                t.status = TestStatus.UNRESOLVED
                t.flags.append("probe ignored (baseline workflow)")
                t.unresolved_reason = "probe ignored: the baseline workflow has no probe investigation"
            else:
                A.apply(t, A._det("accepted", "self-accepted: baseline workflow has no adjudicator", st.spec),
                        Trust.SELF_ACCEPTED)
        self.ensure_suite()
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()):
            return S.EXECUTE
        return S.EVALUATE

    # ------------------------------------------------------------------ EVALUATE
    def _token_target_allows_another_round(self) -> bool:
        target = int(self.mode.get("token_target", 0))
        b = self.state.budget
        used = b.tokens_in + b.tokens_out
        per_round = used / (self.round + 1)
        return target > 0 and self.round + 1 < MAX_ROUNDS and used + per_round <= target

    async def evaluate(self) -> S:
        if self.workflow == "adversarial":
            return await super().evaluate()
        st = self.state
        self.ensure_suite()
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()):
            return S.EXECUTE
        best = E.rank(self.evaluate_all(), st.best_candidate_id)[0]
        if best.candidate_id != st.best_candidate_id:
            st.best_candidate_id = best.candidate_id
            self.log(f"best candidate: {best.candidate_id} (suite v{st.suite.version})")  # type: ignore[union-attr]
        failing = bool(best.failed or best.missing)
        wf = self.workflow
        if wf == "self_repair" and failing and st.iteration < self.cfg.max_repair_iterations:
            st.iteration += 1
            return S.REPAIR_CANDIDATES
        if wf in BUDGETED and self._token_target_allows_another_round():
            self.mode["round"] = self.round + 1
            if wf == "self_repair_budget" and failing:
                st.iteration += 1
                return S.REPAIR_CANDIDATES
            return S.GENERATE  # new samples (C1/C3) or more self-tests (C2, all passing)
        return S.DONE_WITH_FAILURES if failing else S.DONE

    # ------------------------------------------------------------------ self-repair (B2 / C2)
    async def repair_candidates(self) -> S:
        if self.workflow == "adversarial":
            return await super().repair_candidates()
        st, idx = self.state, self.idx()
        best = st.candidate(st.best_candidate_id)  # type: ignore[arg-type]
        key = f"self-repair@{st.iteration}"
        if key not in self._done("repaired"):
            tests = {t.id: t for t in st.all_tests()}
            fails = [{"args": tests[t].input.args, "kwargs": tests[t].input.kwargs,
                      "expected": oracle_text(tests[t].oracle), "observed": r.status.value}
                     for t in st.suite.test_ids  # type: ignore[union-attr]
                     if (r := idx.get((best.id, t))) and r.status != ExecStatus.PASSED]
            cand = await calls.repair_own(self.llm, best.agent, st.spec, best, fails,
                                          f"{best.agent}-fix{st.iteration}",
                                          "Some of your own tests fail. Fix the implementation (or keep it, if "
                                          "you are sure the tests are wrong).")
            self._done("repaired").append(key)
            if cand is not None:
                cand.origin = "repair"
                self.add_candidate(cand)
                self.log(f"self-repair -> {cand.id}")
        return S.EXECUTE
