"""Iterative adversarial competition (``mode["workflow"] == "compete"``, PLAN.md section 3).

Rounds, on the existing states (one extra transition, EVALUATE -> ATTACK):

    round 1:  GENERATE (each agent: own solution + black-box tests) -> ATTACK -> EXECUTE -> ADJUDICATE -> EVALUATE
    round r:  REPAIR_CANDIDATES (= REVISE: each agent revises ITS OWN current version from the verified failures
              against it) -> EXECUTE -> ADJUDICATE -> EVALUATE (regression decision) -> ATTACK (on the others'
              CURRENT versions) -> EXECUTE -> ADJUDICATE -> EVALUATE (scores, stop check)

Rules:
* Ownership: each agent has a lineage ``agent-r0, agent-r1, ...``; its *current version* only changes through its own
  revisions. All versions are kept.
* Cumulative suite: every accepted test from every round stays; every new version runs against all of them.
* Regression: a revision that fails an accepted test its parent passed. ``regression_policy`` "reject" keeps the parent
  as the current version (the owner is told next round); "accept" adopts it anyway (recorded).
* Attacks are validated by the unchanged stack (deterministic -> blinded adjudicator -> probes -> cross-check) and
  deduplicated across rounds (a repeated attack adds its author as co-discoverer).
* Equal opportunity: identical prompts (one neutral competitor role), the same max_tokens, one attack and at most one
  revision per agent per round, equal spending caps. A failed call loses that turn; nobody gets an extra one.
* Winner: verified results only (trusted tests, accepted tests passed, failure clusters, regressions, seeded tie-break).
  No LLM is asked who should win.
* "Converged" means no verified failure remains against any current version, in a COMPLETE round (every attack call
  succeeded and every new test got a verdict). It is NOT proof of correctness. A round with failed calls is
  "incomplete": it can never count as converged or stalled. A round where no attack produced usable evidence stops
  the competition as an infrastructure failure, distinct from convergence, stalls and budget limits.
* Per-stage limits ([competition.solve|blackbox|attack|revise]: max_tokens, effort, max_tests) are fixed at the start
  and identical for every competitor.

Every round is recorded in ``mode["competition"]`` (see ``history_markdown``).
"""

from __future__ import annotations

import difflib
import hashlib
import time
from pathlib import Path
from typing import Any, Optional

from ava import evaluation as E
from ava.agents import calls
from ava.agents.prompts import oracle_text
from ava.budget import call_cost
from ava.config import AppConfig, StageLimits, run_roles
from ava.models import (BudgetState, Evaluation, ExecResult, ExecStatus, Phase, RunState, RunStateName as S,
                        TaskSpec)
from ava.stages import NO_VERDICT, FatalRunError, gather
from ava.stages_loop import RunStages
from ava.workflows import WorkflowStages

MAX_FAILURES_SHOWN = 15
MAX_ADJUDICATION_TRIES = 2  # a test that got no verdict (infrastructure) is sent to the adjudicator once more
LIMITED_STAGES = ("solve", "blackbox", "attack", "revise")
STOP_TEXT = {
    "converged": "converged: no verified failure remains against any current version (evidence, not proof of "
                 "correctness: only the tests the agents found were checked)",
    "stalled": "stalled: no agent changed its code and the latest attacks found no new verified failure",
    "no_improvement": "no progress: no adopted revision fixed a verified failure in the last {patience} "
                      "revision phase(s)",
    "max_rounds": "round limit reached ({max_rounds} attack rounds)",
    "spend_limit": "spending limit: the run budget cannot pay for another round",
    "agent_share": "spending limit: an agent's equal share cannot pay for another round (equal opportunity)",
    "infrastructure": "infrastructure failure: round {round} produced no usable attack evidence ({detail}); this is "
                      "not convergence",
}


# --------------------------------------------------------------------------- setup


def competition_models(cfg: AppConfig, agents: list[str]) -> dict[str, str]:
    return {a: f"{cfg.role(a).provider}:{cfg.role(a).model}" for a in agents}


def apply_model_overrides(cfg: AppConfig, mode: dict[str, Any]) -> None:
    """Re-apply the per-agent model settings a competition was started with (also on resume)."""
    for agent, o in (mode.get("model_overrides") or {}).items():
        if agent in cfg.agents:
            role = cfg.agents[agent]
            role.provider, role.model, role.max_tokens = o["provider"], o["model"], int(o["max_tokens"])


def new_compete_state(run_id: str, spec: TaskSpec, task_dir: Path, cfg: AppConfig, agents: list[str],
                      extra: dict[str, Any], same_model: Optional[str] = None) -> RunState:
    """A fresh competition. ``same_model`` ("provider:model") makes it homogeneous: every competitor runs the
    same model independently. Otherwise each agent keeps its configured model (heterogeneous if they differ).
    Competitors always get the same max_tokens (the smallest configured), so no one can write longer answers."""
    if len(agents) < 2:
        raise FatalRunError("a competition needs at least 2 agents")
    if same_model:
        provider, _, model = same_model.partition(":")
        if not provider or not model:
            raise FatalRunError("--same-model must look like provider:model, e.g. deepseek:deepseek-flash")
    max_tokens = min(cfg.role(a).max_tokens for a in agents)
    overrides = {}
    for a in agents:
        role = cfg.role(a)
        p, m = (provider, model) if same_model else (role.provider, role.model)
        overrides[a] = {"provider": p, "model": m, "max_tokens": max_tokens}
    mode: dict[str, Any] = {"workflow": "compete", "model_overrides": overrides, "non_interactive": True, **extra}
    apply_model_overrides(cfg, mode)
    comp_cfg = cfg.competition
    models = competition_models(cfg, agents)
    share = cfg.max_cost_usd * comp_cfg.agent_share / len(agents)
    mode["competition"] = {
        "settings": {"max_rounds": comp_cfg.max_rounds, "patience": comp_cfg.patience,
                     "regression_policy": comp_cfg.regression_policy, "agent_share": comp_cfg.agent_share,
                     "agent_cap_usd": round(share, 6), "max_tokens": max_tokens,
                     "limits": {st: comp_cfg.limits(st).model_dump() for st in LIMITED_STAGES}},
        "models": models, "kind": "homogeneous" if len(set(models.values())) == 1 else "heterogeneous",
        "round": 1, "phase": "attack", "current": {}, "pending": {}, "feedback": {}, "rounds": [],
        "best_history": [], "progress": [], "stop": None, "winner": None,
    }
    mode["llm_roles"] = run_roles(agents, synthesizer=False)
    return RunState(run_id=run_id, task_id=spec.task_id, task_dir=str(task_dir), spec_versions=[spec],
                    agents=list(agents), mode=mode,
                    budget=BudgetState(max_cost_usd=cfg.max_cost_usd, max_total_tokens=cfg.max_total_tokens,
                                       agent_caps_usd={a: share for a in agents}))


# --------------------------------------------------------------------------- pure helpers


def observed_text(r: Optional[ExecResult]) -> str:
    if r is None:
        return "not executed"
    if r.exception_type:
        return f"raised {r.exception_type}: {r.message}"[:300]
    if r.status in (ExecStatus.TIMEOUT, ExecStatus.RESOURCE_LIMIT):
        return f"{r.status.value} ({r.note or r.message})"[:300]
    if r.status == ExecStatus.WRONG_OUTPUT or r.raw_output_repr:
        extra = f" ({r.message})" if r.message and r.status != ExecStatus.PASSED else ""
        return f"returned {r.raw_output_repr}{extra}"[:300]
    return f"{r.status.value} {r.message}"[:300]


def winner_key(ev: Evaluation, regressions: int, run_id: str, agent: str) -> tuple[Any, ...]:
    """Higher is better. Execution results only; the last element is a fixed, seeded tie-break."""
    tie = int(hashlib.sha256(f"{run_id}:{agent}".encode()).hexdigest()[:8], 16)
    return (*ev.ranking.as_tuple(), -regressions, -tie)


KEY_NAMES = ("passes every trusted test", "passes every accepted test", "accepted tests passed",
             "fewer failure clusters", "fewer regressions", "seeded tie-break (results were identical)")


def decided_by(a: tuple[Any, ...], b: tuple[Any, ...]) -> str:
    for name, x, y in zip(KEY_NAMES, a, b, strict=False):
        if x != y:
            return name
    return "identical"


# --------------------------------------------------------------------------- stages


class CompeteStages(WorkflowStages):
    """Dispatches on ``mode["workflow"]``: ``compete`` handled here, everything else by the parent classes."""

    @property
    def competing(self) -> bool:
        return self.workflow == "compete"

    @property
    def comp(self) -> dict[str, Any]:
        return self.mode["competition"]

    def cand_ids(self) -> list[str]:
        """In a competition only the *active* versions are executed and compared: each agent's current version
        plus revisions awaiting their regression decision. Older versions keep their recorded results."""
        if not self.competing or not self.comp["current"]:
            return super().cand_ids()
        active = list(self.comp["current"].values()) + list(self.comp["pending"].values())
        return list(dict.fromkeys(active))

    def limits(self, stage: str) -> StageLimits:
        """The per-stage limits this competition started with (identical for every competitor)."""
        saved = self.comp["settings"].get("limits", {}).get(stage)
        return StageLimits(**saved) if saved else self.cfg.competition.limits(stage)

    def llm_roles(self) -> list[str]:
        if self.competing:
            return run_roles(self.state.agents, synthesizer=False)
        return super().llm_roles()

    async def execute_pending(self, only: Optional[list[str]] = None) -> None:
        if not self.competing:
            return await super().execute_pending(only)
        n, t0 = len(self.state.results), time.monotonic()
        await super().execute_pending(only)
        marks = self.comp.setdefault("marks", {"usage": {}, "results": 0, "time": time.time()})
        marks["exec_s"] = marks.get("exec_s", 0.0) + (time.monotonic() - t0)
        marks["exec_runs"] = marks.get("exec_runs", 0) + len(self.state.results) - n

    # ------------------------------------------------------------------ bookkeeping
    def _round_record(self) -> dict[str, Any]:
        r = self.comp["round"]
        rounds = self.comp["rounds"]
        if not rounds or rounds[-1]["round"] != r:
            rounds.append({"round": r, "blackbox": {}, "attacks": {}, "verdicts": {}, "failures": {},
                           "scores": {}, "revisions": {}, "usage": {}, "sandbox_ms": {}, "wall_s": {}})
        return rounds[-1]

    def _usage_snapshot(self) -> dict[str, dict[str, float]]:
        b = self.state.budget
        return {name: {"tokens_in": c.tokens_in, "tokens_out": c.tokens_out, "usd": c.usage_reported_usd,
                       "calls": c.calls, "latency_ms": c.latency_ms, "failed_calls": c.failed_calls,
                       "retries": c.retries, "retry_wait_s": c.retry_wait_s, "unconfirmed_usd": c.unconfirmed_usd,
                       "reasoning_tokens": c.reasoning_tokens, "billed_usd": c.billed_usd}
                for name, c in b.per_agent.items()}

    def _close_phase(self, rec: dict[str, Any], phase: str) -> None:
        """Record what this phase actually used: tokens, cost, model calls per agent, sandbox and wall time."""
        marks = self.comp.setdefault("marks", {"usage": {}, "results": 0, "time": time.time()})
        now = self._usage_snapshot()
        delta = {}
        for name, u in now.items():
            before = marks["usage"].get(name, {})
            d = {k: round(v - before.get(k, 0), 6) for k, v in u.items()}
            if any(d.values()):
                delta[name] = d
        rec["usage"][phase] = delta
        rec["sandbox_ms"][phase] = round(marks.get("exec_s", 0.0) * 1000, 1)
        rec.setdefault("test_runs", {})[phase] = marks.get("exec_runs", 0)
        rec["wall_s"][phase] = round(time.time() - marks["time"], 2)
        self.comp["marks"] = {"usage": now, "results": len(self.state.results), "time": time.time()}

    def _add(self, agent: str, tests: list[Any]) -> dict[str, Any]:
        before = {t.id for t in self.state.all_tests()}
        n = self.add_tests(tests)
        new_ids = [t.id for t in self.state.tests if t.id not in before]
        return {"proposed": len(tests), "new": n, "duplicates": len(tests) - n, "new_test_ids": new_ids}

    def _evaluate_active(self) -> dict[str, Evaluation]:
        st = self.state
        suite = self.ensure_suite()
        trusted = {t.id for t in st.spec.trusted_tests}
        idx = self.idx()
        evals = {cid: E.evaluate(cid, suite, trusted, idx) for cid in self.cand_ids()}
        st.evaluations = [e for e in st.evaluations
                          if not (e.suite_version == suite.version and e.candidate_id in evals)] + list(evals.values())
        return evals

    # ------------------------------------------------------------------ GENERATE (round 1)
    async def generate(self) -> S:
        if not self.competing:
            return await super().generate()
        st, spec = self.state, self.state.spec
        rec = self._round_record()
        self.comp.setdefault("marks", {"usage": self._usage_snapshot(), "results": len(st.results),
                                       "time": time.time()})
        jobs, kinds = [], []
        for agent in st.agents:
            cid = f"{agent}-r0"
            if cid not in super().cand_ids() and agent not in self._done("solve_failed"):
                jobs.append(calls.solve(self.llm, agent, spec, cid, 0, meta={"iteration": 1}, neutral=True,
                                        limits=self.limits("solve")))
                kinds.append(("solve", agent))
            if agent not in self._done("blackbox_done"):
                jobs.append(calls.blackbox(self.llm, agent, spec, 1, meta={"iteration": 1}, neutral=True,
                                           limits=self.limits("blackbox")))
                kinds.append(("blackbox", agent))
        for (kind, agent), res in zip(kinds, await gather(*jobs), strict=True):
            if kind == "solve":
                if res is None:
                    self._done("solve_failed").append(agent)
                    st.failed_steps.append(f"solve/{agent}")
                    rec.setdefault("incomplete", []).append(f"{agent}'s solve call failed")
                else:
                    self.add_candidate(res)
            else:
                tests, ok = res
                rec["blackbox"][agent] = self._add(agent, tests)
                self._done("blackbox_done").append(agent)
                if not ok:
                    st.failed_steps.append(f"blackbox/{agent}")
                    rec.setdefault("incomplete", []).append(f"{agent}'s black-box test call failed")
        for c in st.candidates:
            self.comp["current"].setdefault(c.agent, c.id)
        if len(self.comp["current"]) < 2:
            raise FatalRunError(f"only {len(self.comp['current'])} competitor(s) produced a solution; 2 needed")
        self.log(f"round 1: {len(self.comp['current'])} independent implementations")
        return S.ATTACK

    # ------------------------------------------------------------------ ATTACK (every round)
    async def attack(self) -> S:
        if not self.competing:
            return await super().attack()
        st, r = self.state, self.comp["round"]
        rec = self._round_record()
        current = self.comp["current"]
        jobs, agents = [], []
        for agent in st.agents:
            key = f"{agent}@{r}"
            if agent not in current or key in self._done("attacked"):
                continue
            targets = [st.candidate(current[a]) for a in st.agents if a != agent and a in current]
            if targets:
                why: list[str] = []
                dropped: list[str] = []
                jobs.append(calls.attack(self.llm, agent, st.spec, targets, Phase.ATTACK, r, neutral=True,
                                         limits=self.limits("attack"), failure=why, dropped=dropped))
                agents.append((agent, key, why, dropped))
        for (agent, key, why, dropped), (tests, mapping, ok) in zip(agents, await gather(*jobs), strict=True):
            st.attack_labels[f"attack/{agent}/{r}"] = mapping
            rec["attacks"][agent] = {"targets": mapping, **self._add(agent, tests), "ok": ok}
            if dropped:  # unusable items of a usable reply: left out, the rest kept
                rec["attacks"][agent]["dropped"] = dropped
            self._done("attacked").append(key)
            if not ok:
                st.failed_steps.append(f"attack/{agent}/{r}")
                rec["attacks"][agent]["failure"] = (why[0] if why else "") or "call failed"
            a = rec["attacks"][agent]
            self.log(f"round {r}: {agent} attacked {', '.join(mapping.values())}: {a['proposed']} tests "
                     f"({a['new']} new, {a['duplicates']} already known)")
        self.comp["phase"] = "attack"
        return S.EXECUTE

    # ------------------------------------------------------------------ ADJUDICATE
    async def adjudicate(self) -> S:
        if not self.competing:
            return await super().adjudicate()
        self.interactive = False  # Phase 1: ambiguous tests are excluded, never asked (no spec revision mid-match)
        for t in self.state.tests:  # a test that got no verdict because a call failed gets one more chance
            tries = sum(1 for f in t.flags if f.startswith(NO_VERDICT))
            if t.status.value == "unresolved" and t.unresolved_reason.startswith(NO_VERDICT) \
                    and tries < MAX_ADJUDICATION_TRIES:
                t.status, t.unresolved_reason = type(t.status)("pending"), ""
                self.log(f"re-adjudicating {t.id} (no verdict last time)")
        return await RunStages.adjudicate(self)

    # ------------------------------------------------------------------ REVISE (between rounds)
    def _failures(self, ev: Evaluation) -> list[dict[str, Any]]:
        st, idx = self.state, self.idx()
        tests = {t.id: t for t in st.all_tests()}
        trusted = {t.id for t in st.spec.trusted_tests}
        out = []
        for i, tid in enumerate((ev.failed + ev.missing)[:MAX_FAILURES_SHOWN], 1):
            t = tests[tid]
            out.append({"test": f"T{i}", "args": t.input.args, "kwargs": t.input.kwargs,
                        "expected": oracle_text(t.oracle), "observed": observed_text(idx.get((ev.candidate_id, tid))),
                        "requirement": "a trusted example from the specification" if tid in trusted
                        else (t.spec_reference or "(validated against the specification)")})
        return out

    async def repair_candidates(self) -> S:
        if not self.competing:
            return await super().repair_candidates()
        st, r = self.state, self.comp["round"]
        rec = self._round_record()
        evals = self._evaluate_active()
        jobs, agents = [], []
        for agent in st.agents:
            cur = self.comp["current"].get(agent)
            key = f"{agent}@{r}"
            if cur is None or key in self._done("revised"):
                continue
            failures = self._failures(evals[cur])
            feedback = self.comp["feedback"].get(agent, [])
            if not failures:
                rec["revisions"][agent] = {"from": cur, "to": None, "outcome": "no verified failures: nothing to "
                                           "revise", "failures_shown": 0}
                self._done("revised").append(key)
                continue
            n = sum(1 for c in st.candidates if c.agent == agent)
            jobs.append(calls.revise(self.llm, agent, st.spec, st.candidate(cur), failures, feedback,
                                     f"{agent}-r{n}", r, limits=self.limits("revise")))
            agents.append((agent, key, cur, failures))
        for (agent, key, cur, failures), (cand, outcome) in zip(agents, await gather(*jobs), strict=True):
            entry = {"from": cur, "to": None, "outcome": outcome, "failures_shown": len(failures),
                     "failing_tests": evals[cur].failed + evals[cur].missing}
            if cand is not None:
                self.add_candidate(cand)
                self.comp["pending"][agent] = cand.id
                entry.update(to=cand.id, explanation=cand.explanation)
            elif outcome.startswith("call failed"):
                entry["call_failed"] = True
                st.failed_steps.append(f"revise/{agent}/{r}")
            rec["revisions"][agent] = entry
            self._done("revised").append(key)
            self.log(f"round {r}: {agent} {outcome}" + (f" -> {cand.id}" if cand else ""))
        self.comp["phase"] = "revise"
        return S.EXECUTE

    # ------------------------------------------------------------------ EVALUATE
    async def evaluate(self) -> S:
        if not self.competing:
            return await super().evaluate()
        st = self.state
        self.ensure_suite()
        if E.pending_pairs(self.cand_ids(), st.all_tests(), self.idx()):
            return S.EXECUTE
        evals = self._evaluate_active()
        rec = self._round_record()
        if self.comp["phase"] == "revise":
            self._decide_revisions(evals, rec)
            self._close_phase(rec, "revise")
            self.comp["round"] += 1
            self.comp["phase"] = "attack"
            stop = self._affordability_stop()
            if stop:
                return self._finish(stop)
            return S.ATTACK
        # after an attack round: record, then decide whether to continue
        self._record_round(evals, rec)
        self._close_phase(rec, "generate+attack" if rec["round"] == 1 else "attack")
        stop = self._stop_reason(evals, rec) or self._affordability_stop()
        if stop:
            return self._finish(stop)
        return S.REPAIR_CANDIDATES

    def _decide_revisions(self, evals: dict[str, Evaluation], rec: dict[str, Any]) -> None:
        policy = self.comp["settings"]["regression_policy"]
        tests = {t.id: t for t in self.state.all_tests()}
        idx = self.idx()
        for agent, new_id in list(self.comp["pending"].items()):
            parent = self.comp["current"][agent]
            old, new = evals[parent], evals[new_id]
            regressed = [t for t in old.passed if t not in new.passed]
            fixed = [t for t in old.failed + old.missing if t in new.passed]
            adopt = not regressed or policy == "accept"
            entry = rec["revisions"].setdefault(agent, {"from": parent})
            entry.update(fixed=fixed, regressed=regressed, adopted=adopt)
            if adopt:
                self.comp["current"][agent] = new_id
                self.comp["feedback"].pop(agent, None)
                entry["decision"] = (f"adopted: fixes {len(fixed)} verified failure(s)"
                                     + (f", but regresses {len(regressed)} test(s) (policy: accept)" if regressed
                                        else ", no regressions"))
            else:
                self.comp["feedback"][agent] = [
                    {"args": tests[t].input.args, "kwargs": tests[t].input.kwargs,
                     "expected": oracle_text(tests[t].oracle), "observed": observed_text(idx.get((new_id, t)))}
                    for t in regressed[:MAX_FAILURES_SHOWN]]
                entry["decision"] = (f"rejected: breaks {len(regressed)} test(s) that {parent} passes "
                                     f"(policy: reject); {parent} stays current")
            self.log(f"round {self.comp['round']}: {agent} {new_id} {entry['decision']}")
        self.comp["pending"] = {}
        self.comp["progress"].append(any(v.get("adopted") and v.get("fixed") for v in rec["revisions"].values()))
        failed = [a for a, v in rec["revisions"].items() if v.get("call_failed")]
        self.comp.setdefault("revise_failed", []).append(failed)

    def _record_round(self, evals: dict[str, Evaluation], rec: dict[str, Any]) -> None:
        st = self.state
        new_ids = {tid for a in rec["attacks"].values() for tid in a.get("new_test_ids", [])}
        new_ids |= {tid for b in rec["blackbox"].values() for tid in b.get("new_test_ids", [])}
        verdicts: dict[str, int] = {}
        for t in st.tests:
            if t.id in new_ids:
                verdicts[t.status.value] = verdicts.get(t.status.value, 0) + 1
        rec["verdicts"] = verdicts
        suite = st.suite
        trusted = {t.id for t in st.spec.trusted_tests}
        for agent, cid in self.comp["current"].items():
            ev = evals[cid]
            rec["failures"][cid] = ev.failed + ev.missing
            rec["scores"][agent] = {"version": cid, "trusted_ok": ev.ranking.passes_all_trusted,
                                    "mandatory_passed": len(ev.passed),
                                    "mandatory_total": len(suite.test_ids) if suite else 0,
                                    "accepted_passed": ev.ranking.accepted_passed,
                                    "accepted_total": len([t for t in suite.test_ids if t not in trusted]) if suite
                                    else 0, "clusters": ev.ranking.failure_clusters}
        rec["new_verified_failures"] = sorted({t for cid in self.comp["current"].values()
                                               for t in evals[cid].failed if t in new_ids})
        no_verdict = {t.id: t.unresolved_reason for t in st.tests
                      if t.id in new_ids and t.unresolved_reason.startswith(NO_VERDICT)}
        rec["no_verdict"] = no_verdict
        incomplete = rec.setdefault("incomplete", [])
        for agent, a in rec["attacks"].items():
            if not a.get("ok", True):
                incomplete.append(f"{agent}'s attack call failed: {a.get('failure', '')[:160]}")
        if no_verdict:
            incomplete.append(f"{len(no_verdict)} new test(s) got no adjudicator verdict: "
                              f"{sorted(set(no_verdict.values()))[0][:160]}")
        best = max(((int(evals[c].ranking.passes_all_trusted), -len(evals[c].failed + evals[c].missing))
                    for c in self.comp["current"].values()))
        self.comp["best_history"].append(list(best))
        self.log(f"round {rec['round']}: " + ", ".join(
            f"{a} {s['version']} {s['mandatory_passed']}/{s['mandatory_total']}" for a, s in rec["scores"].items()))

    def _no_evidence(self, rec: dict[str, Any]) -> Optional[str]:
        """Why this attack round produced no usable attack evidence at all, or None if it produced some."""
        attacks = rec.get("attacks", {})
        if attacks and all(not a.get("ok", True) for a in attacks.values()):
            return "every attack call failed"
        new_attack_tests = {tid for a in attacks.values() for tid in a.get("new_test_ids", [])}
        if new_attack_tests and new_attack_tests <= set(rec.get("no_verdict", {})):
            return "no new attack test got an adjudicator verdict"
        return None

    def _stop_reason(self, evals: dict[str, Evaluation], rec: dict[str, Any]) -> Optional[str]:
        """Stop rules, in order. Convergence, stalls and lack of progress are only concluded from complete
        evidence: a round (or revision phase) with failed calls never counts for them."""
        settings, r = self.comp["settings"], self.comp["round"]
        complete = not rec.get("incomplete")
        if self._no_evidence(rec):
            return "infrastructure"
        if complete and all(not (evals[c].failed or evals[c].missing) for c in self.comp["current"].values()):
            return "converged"
        revise_failed = self.comp.get("revise_failed", [])
        if r > 1 and complete and not (revise_failed and revise_failed[-1]):
            prev = self.comp["rounds"][-2] if len(self.comp["rounds"]) > 1 else {}
            changed = any(v.get("adopted") for v in prev.get("revisions", {}).values())
            if not changed and not rec["new_verified_failures"]:
                return "stalled"
        progress, p = self.comp["progress"], settings["patience"]
        if len(progress) >= p and not any(progress[-p:]) and not any(revise_failed[-p:]):
            return "no_improvement"
        if r >= settings["max_rounds"]:
            return "max_rounds"
        return None

    def _worst_call(self, role_name: str, stage: Optional[str] = None) -> float:
        role = self.cfg.role(role_name)
        limit = (self.limits(stage).max_tokens if stage else None) or role.max_tokens
        return call_cost(self.llm.budget.price(role.model), self.cfg.competition.est_input_tokens, limit)

    def _affordability_stop(self) -> Optional[str]:
        """Before another round: can EVERY agent pay for its revision and attack, and the run for adjudication?
        If not, stop now rather than give some agents a turn the others cannot have."""
        budget = self.llm.budget
        need = 0.0
        for agent in self.comp["current"]:
            per_agent = self._worst_call(agent, "revise") + self._worst_call(agent, "attack")
            remaining = budget.agent_remaining_usd(agent)
            if remaining is not None and remaining < per_agent:
                return "agent_share"
            need += per_agent
        need += 2 * self._worst_call("adjudicator")
        if budget.remaining_usd() < need:
            return "spend_limit"
        return None

    def _finish(self, reason: str) -> S:
        st, comp = self.state, self.comp
        evals = self._evaluate_active()
        regressions = {a: 0 for a in comp["current"]}
        for rec in comp["rounds"]:
            for agent, rv in rec["revisions"].items():
                if rv.get("regressed"):
                    regressions[agent] = regressions.get(agent, 0) + 1
        ranking = sorted(((winner_key(evals[cid], regressions[a], st.run_id, a), a, cid)
                          for a, cid in comp["current"].items()), reverse=True)
        table = []
        for key, agent, cid in ranking:
            ev = evals[cid]
            table.append({"agent": agent, "version": cid, "passes_all_trusted": ev.ranking.passes_all_trusted,
                          "mandatory_passed": len(ev.passed), "mandatory_failed": len(ev.failed + ev.missing),
                          "accepted_passed": ev.ranking.accepted_passed, "clusters": ev.ranking.failure_clusters,
                          "regressions": regressions[agent]})
        (wkey, wagent, wcid) = ranking[0]
        # identical verified results (everything but the seeded tie-break) are a tie, and are reported as one
        tied = [cid for key, _a, cid in ranking if key[:-1] == wkey[:-1]]
        total = table[0]['mandatory_passed'] + table[0]['mandatory_failed']
        if len(tied) > 1:
            why = (f"tie: {', '.join(tied)} have identical verified results ({table[0]['mandatory_passed']} of "
                   f"{total} mandatory tests pass each); {wcid} is listed first only by the seeded tie-break, "
                   "which says nothing about quality")
        else:
            why = f"{wcid} ranks first on verified results: {table[0]['mandatory_passed']} of {total} mandatory " \
                  "tests pass"
            if len(ranking) > 1:
                why += f"; ahead of {ranking[1][2]} on: {decided_by(wkey, ranking[1][0])}"
        comp["winner"] = {"agent": wagent, "version": wcid, "reason": why, "ranking": table,
                          "selected_by": "execution results only (no LLM preference)",
                          "tie": tied if len(tied) > 1 else []}
        settings = comp["settings"]
        last = comp["rounds"][-1] if comp["rounds"] else {}
        detail = STOP_TEXT[reason].format(**settings, round=comp["round"], detail=self._no_evidence(last) or "")
        incomplete = [(rec["round"], rec["incomplete"]) for rec in comp["rounds"] if rec.get("incomplete")]
        comp["stop"] = {"reason": reason, "after_round": comp["round"], "detail": detail,
                        "incomplete_rounds": [r for r, _ in incomplete]}
        st.best_candidate_id = wcid
        clean = not table[0]["mandatory_failed"]
        head = f"Tie between {', '.join(tied)}" if len(tied) > 1 else f"Winner: {wcid}"
        st.final_message = (f"{detail}. {head} ({why}). "
                            + ("It passes every validated test: evidence, not proof of correctness."
                               if clean else f"It still fails {table[0]['mandatory_failed']} validated test(s)."))
        if incomplete:
            st.final_message += (" Incomplete evidence (failed calls) in round(s) "
                                 + ", ".join(str(r) for r, _ in incomplete) + ": see the history.")
        self.log(f"competition over after round {comp['round']}: {reason}; winner {wcid}")
        return S.DONE if clean and reason != "infrastructure" and not incomplete else S.DONE_WITH_FAILURES


# --------------------------------------------------------------------------- history (report / ava history)


def _n(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


def _code_lines(code: str) -> list[str]:
    return ["```python", *code.rstrip().splitlines(), "```"]


def history_markdown(state: RunState, code: bool = False) -> list[str]:
    """The whole competition, round by round: versions, attacks, verified failures, revisions, the winner."""
    comp = state.mode.get("competition")
    if not comp:
        return []
    tests = {t.id: t for t in state.all_tests()}
    s = comp["settings"]
    out = ["## Competition history", "",
           f"- Competitors: {', '.join(f'{a} ({m})' for a, m in comp['models'].items())} — **{comp['kind']}**",
           f"- Settings: up to {s['max_rounds']} attack rounds, patience {s['patience']}, regression policy "
           f"**{s['regression_policy']}**, equal cap ${s['agent_cap_usd']:.4f} and max_tokens {s['max_tokens']} "
           "per competitor"]
    lim = {st: {k: v for k, v in d.items() if v is not None} for st, d in s.get("limits", {}).items()}
    lim = {st: d for st, d in lim.items() if d}
    if lim:
        out.append("- Per-stage limits (same for every competitor): "
                   + "; ".join(f"{st} " + ", ".join(f"{k} {v}" for k, v in d.items()) for st, d in lim.items()))
    out.append("")

    def tdesc(tid: str) -> str:
        t = tests.get(tid)
        if t is None:
            return tid
        args = ", ".join(repr(a) for a in t.input.args)
        return f"`{tid}` {state.spec.function_name}({args}) → {oracle_text(t.oracle)}"

    idx = E.index_results(state.results)
    if code:
        out += ["### Initial implementations", ""]
        for c in state.candidates:
            if c.round == 0 and c.origin == "solve":
                out += [f"**{c.id}**", *_code_lines(c.code), ""]
    for rec in comp["rounds"]:
        out += [f"### Round {rec['round']}", ""]
        for agent, b in rec.get("blackbox", {}).items():
            out.append(f"- {agent} wrote {_n(b['proposed'], 'black-box test')} from the spec ({b['new']} new, "
                       f"{b['duplicates']} already known)")
        for agent, a in rec.get("attacks", {}).items():
            out.append(f"- **{agent}** attacked {', '.join(a['targets'].values())}: {_n(a['proposed'], 'test')}, {a['new']} "
                       f"new, {a['duplicates']} already known"
                       + ("" if a.get("ok", True) else f" (call failed: {a.get('failure', 'unknown')})")
                       + (f"; {_n(len(a['dropped']), 'unusable test')} in the reply left out "
                          f"({'; '.join(a['dropped'][:3])})" if a.get("dropped") else ""))
            for tid in a.get("new_test_ids", []):
                t = tests.get(tid)
                if t is not None:
                    out.append(f"    - {tdesc(tid)} — {t.status.value}"
                               + (f" ({t.adjudication.reasoning})" if t.adjudication and t.status.value == "rejected"
                                  else f" ({t.unresolved_reason})" if t.unresolved_reason else ""))
        if rec.get("verdicts"):
            out.append(f"- Validation of this round's new tests: {rec['verdicts']}")
        if rec.get("incomplete"):
            out.append("- **Incomplete round** (cannot count as converged or stalled): " + "; ".join(rec["incomplete"]))
        if rec.get("failures"):
            out.append("- Verified failures against the current versions:")
            for cid, fails in rec["failures"].items():
                if not fails:
                    out.append(f"    - {cid}: none")
                for tid in fails:
                    out.append(f"    - {cid} fails {tdesc(tid)}; observed: {observed_text(idx.get((cid, tid)))}")
        if rec.get("scores"):
            out.append("- Scores: " + "; ".join(f"{a} {v['version']}: {v['mandatory_passed']}/{v['mandatory_total']}"
                                                for a, v in rec["scores"].items()))
        for agent, rv in rec.get("revisions", {}).items():
            line = f"- Revision by **{agent}** ({rv.get('from')}): {rv.get('outcome', '')}"
            if rv.get("to"):
                line += f" → {rv['to']}; {rv.get('decision', 'pending')}"
                if rv.get("fixed") is not None:
                    line += f" (fixed {len(rv.get('fixed', []))}, regressed {len(rv.get('regressed', []))})"
            out.append(line)
            if rv.get("explanation"):
                out.append(f"    - agent's explanation: {rv['explanation']}")
            if code and rv.get("to"):
                old = next((c.code for c in state.candidates if c.id == rv["from"]), "")
                new = next((c.code for c in state.candidates if c.id == rv["to"]), "")
                diff = difflib.unified_diff(old.splitlines(), new.splitlines(), rv["from"], rv["to"], lineterm="")
                out += ["```diff", *diff, "```"]
        use = rec.get("usage", {})
        if use:
            parts = []
            for phase, per in use.items():
                tin = sum(v.get("tokens_in", 0) for v in per.values())
                tout = sum(v.get("tokens_out", 0) for v in per.values())
                usd = sum(v.get("usd", 0) for v in per.values())
                ncalls = sum(v.get("calls", 0) for v in per.values())
                failed = sum(v.get("failed_calls", 0) for v in per.values())
                retries = sum(v.get("retries", 0) for v in per.values())
                unconf = sum(v.get("unconfirmed_usd", 0) for v in per.values())
                reason_t = sum(v.get("reasoning_tokens", 0) for v in per.values())
                billed = sum(v.get("billed_usd", 0) for v in per.values())
                extra = (f" ({int(failed)} unusable)" if failed else "") + (
                    f", {int(retries)} provider retries" if retries else "") + (
                    f", {int(reason_t)} of them reasoning" if reason_t else "")
                parts.append(f"{phase}: {int(ncalls)} model calls{extra}, {int(tin)} in / {int(tout)} out tokens, "
                             f"${usd:.4f} model cost" + (f" + ${unconf:.4f} unconfirmed" if unconf else "")
                             + (f" (billed ${billed:.4f})" if abs(billed - usd - unconf) > 1e-9 else "") + ", "
                             f"{rec.get('test_runs', {}).get(phase, 0)} test runs in "
                             f"{rec['sandbox_ms'].get(phase, 0) / 1000:.1f}s, "
                             f"wall {rec['wall_s'].get(phase, 0):.1f}s")
            out.append("- Usage: " + " | ".join(parts))
        out.append("")
    if comp.get("stop"):
        out += ["### Result", "", f"- Stopped after round {comp['stop']['after_round']}: {comp['stop']['detail']}"]
    w = comp.get("winner")
    if w:
        title = f"**Tie: {', '.join(w['tie'])}**" if w.get("tie") else f"**Winner: {w['version']}** ({w['agent']})"
        out += [f"- {title}, selected by {w['selected_by']}: {w['reason']}", "",
                "| rank | agent | version | trusted ok | mandatory passed | failed | clusters | regressions |",
                "|---|---|---|---|---|---|---|---|"]
        for i, row in enumerate(w["ranking"], 1):
            out.append(f"| {i} | {row['agent']} | {row['version']} | {row['passes_all_trusted']} | "
                       f"{row['mandatory_passed']} | {row['mandatory_failed']} | {row['clusters']} | "
                       f"{row['regressions']} |")
        if code:
            win = next(c for c in state.candidates if c.id == w["version"])
            out += ["", "Winning code:", *_code_lines(win.code)]
    per_agent = state.budget.per_agent
    if per_agent:
        out += ["", "Total usage per role: " + "; ".join(
            f"{a}: {c.calls} calls ({c.failed_calls} unusable, {c.retries} provider retries), {c.tokens_in} in / "
            f"{c.tokens_out} out tokens, ${c.usage_reported_usd:.4f} model cost"
            + (f" + ${c.unconfirmed_usd:.4f} unconfirmed" if c.unconfirmed_usd else "")
            + (f", billed ${c.billed_usd:.4f}" if abs(c.billed_usd - c.usage_reported_usd - c.unconfirmed_usd) > 1e-9
               else "")
            for a, c in per_agent.items())]
    return out
