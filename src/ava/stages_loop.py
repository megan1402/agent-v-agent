"""Spec revision, candidate repair, evaluation, synthesis and the verification loop (state handlers).

Each handler returns the NAME of the next state; only orchestrator.py applies transitions.
"""

from __future__ import annotations

from typing import Optional

from ava import evaluation as E
from ava.agents import calls
from ava.agents.prompts import oracle_text
from ava.models import (Evaluation, ExecStatus, Phase, RejectedRegression, RunStateName as S, TestStatus)
from ava.stages import Stages, gather
from ava.synthesis import confirm_root_causes, replacement_decision, synthesize, verify_repair


class RunStages(Stages):
    """All state handlers (generation/adjudication from Stages, plus the loop below)."""

    def replacement_rule(self, new: Evaluation, best: Optional[Evaluation]) -> tuple[bool, list[str], str]:
        """VERIFY: may ``new`` replace the best? (replace, regressed tests, reason)"""
        return replacement_decision(new, best)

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
                replace, regressed, reason = self.replacement_rule(new, best)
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
