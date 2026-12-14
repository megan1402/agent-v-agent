"""Synthesis and repair calls, root-cause bookkeeping, and the best-candidate replacement rule."""

from __future__ import annotations

from typing import Any, Optional

from ava.agents import prompts as P
from ava.agents.calls import labels
from ava.agents.roles import system_prompt
from ava.evaluation import ResultIndex, at_least_as_good, cluster_key, regressions
from ava.llm import LLM
from ava.models import Candidate, Evaluation, ExecStatus, RootCauseClaim, TaskSpec, TestCase


def failure_table(cands: list[tuple[str, Candidate]], suite_ids: list[str], tests: dict[str, TestCase],
                  idx: ResultIndex) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
    """Failing mandatory tests per candidate, labelled F1..Fn. Returns (rows, label -> (cand id, test id))."""
    rows, fmap = [], {}
    for label, c in cands:
        for tid in suite_ids:
            r = idx.get((c.id, tid))
            if r is None or r.status in (ExecStatus.PASSED, ExecStatus.INFRA_ERROR):
                continue
            t = tests[tid]
            fl = f"F{len(rows) + 1}"
            fmap[fl] = (c.id, tid)
            rows.append({"label": fl, "candidate": label, "args": t.input.args, "kwargs": t.input.kwargs,
                         "expected": P.oracle_text(t.oracle), "observed": f"{r.status.value}: "
                         f"{r.exception_type or ''} {r.raw_output_repr or r.message}".strip()[:300]})
    return rows, fmap


def claims(root_causes: list[P.RootCause], fmap: dict[str, tuple[str, str]], idx: ResultIndex) -> list[RootCauseClaim]:
    out = []
    for rc in root_causes:
        pairs = [fmap[f] for f in rc.failure_labels if f in fmap]
        keys = sorted({cluster_key(idx[p]) for p in pairs if p in idx})
        out.append(RootCauseClaim(description=rc.description, fix=rc.fix, cluster_keys=keys,
                                  test_ids=sorted({tid for _, tid in pairs})))
    return out


def confirm_root_causes(cand: Candidate, idx: ResultIndex) -> None:
    """A root cause counts only if it names several clusters AND the new candidate passes all their tests."""
    for rc in cand.root_causes:
        gone = all((r := idx.get((cand.id, tid))) is not None and r.status == ExecStatus.PASSED for tid in rc.test_ids)
        rc.confirmed = len(rc.cluster_keys) >= 2 and bool(rc.test_ids) and gone


async def synthesize(llm: LLM, spec: TaskSpec, ranked: list[Candidate], evals: dict[str, Evaluation],
                     suite_ids: list[str], tests: dict[str, TestCase], idx: ResultIndex, cid: str,
                     iteration: int) -> tuple[Optional[Candidate], dict[str, Any]]:
    """The synthesizer may pick, repair, combine or rewrite; it must explain its choice."""
    named = list(zip(labels(len(ranked)), ranked, strict=True))
    rows, fmap = failure_table(named, suite_ids, tests, idx)
    passing = {lbl: len(evals[c.id].passed) for lbl, c in named if c.id in evals}
    out, usage = await llm.call("synthesizer", "synthesize", system_prompt("synthesizer"),
                                P.synth_prompt(spec, [(lbl, c.code) for lbl, c in named], rows, passing), P.SynthOut,
                                meta={"spec_version": spec.version, "iteration": iteration})
    if out is None:
        return None, {"decision": "failed", "explanation": "synthesizer produced no valid output"}
    lmap = {lbl: c.id for lbl, c in named}
    parents = [lmap[b] for b in out.based_on if b in lmap] or [ranked[0].id]
    decision = {"candidate_id": cid, "decision": out.decision, "based_on": parents, "explanation": out.explanation,
                "addressed_failures": [fmap[f][1] for f in out.addressed_failures if f in fmap],
                "spec_version": spec.version, "iteration": iteration}
    code = out.code
    if out.decision == "pick" and not code.strip():
        code = llm_pick_code(named, out.based_on)
    cand = Candidate(id=cid, agent="synthesizer", round=iteration, spec_version=spec.version, code=code,
                     approach=out.explanation[:500], parent_ids=parents, usage=usage, origin="synth",
                     explanation=out.explanation, root_causes=claims(out.root_causes, fmap, idx))
    return cand, decision


def llm_pick_code(named: list[tuple[str, Candidate]], based_on: list[str]) -> str:
    for lbl, c in named:
        if lbl in based_on:
            return c.code
    return named[0][1].code


async def verify_repair(llm: LLM, spec: TaskSpec, best: Candidate, suite_ids: list[str], tests: dict[str, TestCase],
                        idx: ResultIndex, cid: str, iteration: int) -> Optional[Candidate]:
    """Repair the current best against its failing accepted tests."""
    rows, fmap = failure_table([("Candidate A", best)], suite_ids, tests, idx)
    out, usage = await llm.call("synthesizer", "verify_repair", system_prompt("synthesizer"),
                                P.verify_repair_prompt(spec, best.code, rows), P.RepairOut,
                                meta={"spec_version": spec.version, "iteration": iteration})
    if out is None or not out.changed or not out.code.strip():
        return None
    return Candidate(id=cid, agent="synthesizer", round=iteration, spec_version=spec.version, code=out.code,
                     parent_ids=[best.id], usage=usage, origin="verify_repair", explanation=out.explanation,
                     root_causes=claims(out.root_causes, fmap, idx))


def replacement_decision(new: Evaluation, best: Optional[Evaluation]) -> tuple[bool, list[str], str]:
    """Replace the best only if no regression AND ranks at least as high. Returns (replace, regressed, reason)."""
    if best is None:
        return True, [], "no previous best"
    regressed = regressions(new, best)
    if regressed:
        return False, regressed, f"regression: fails {len(regressed)} test(s) the current best passes"
    if not at_least_as_good(new, best):
        return False, [], "ranks lower than the current best"
    return True, [], "passes everything the best passes and ranks at least as high"
