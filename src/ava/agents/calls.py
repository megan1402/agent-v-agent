"""Agent steps. They only produce structured data through the LLM layer: they never run code and never
touch run state (the orchestrator merges what they return)."""

from __future__ import annotations

from typing import Any, Optional

from ava.agents import prompts as P
from ava.agents.roles import system_prompt
from ava.config import StageLimits
from ava.llm import LLM
from ava.models import Candidate, Complexity, Phase, TaskSpec, TestCase, Usage


def labels(n: int) -> list[str]:
    """Anonymous labels: Candidate A, Candidate B, ..."""
    return [f"Candidate {chr(ord('A') + i)}" for i in range(n)]


def _lim(limits: Optional[StageLimits]) -> dict[str, Any]:
    """Per-stage overrides for llm.call (competitions: identical for every competitor)."""
    return {} if limits is None else {"max_tokens": limits.max_tokens, "effort": limits.effort}


def _role(llm: LLM, agent: str, neutral: bool) -> str:
    """The system-prompt role: competitions use one neutral role for every competitor."""
    return "competitor" if neutral else llm.cfg.role(agent).role


async def solve(llm: LLM, agent: str, spec: TaskSpec, cid: str, round_: int,
                meta: Optional[dict[str, Any]] = None, neutral: bool = False,
                limits: Optional[StageLimits] = None) -> Optional[Candidate]:
    """Independent solution from the spec only."""
    role = _role(llm, agent, neutral)
    out, usage = await llm.call(agent, "solve", system_prompt(role), P.solve_prompt(spec), P.SolveOut,
                                meta={"spec_version": spec.version, **(meta or {})}, **_lim(limits))
    if out is None:
        return None
    return Candidate(id=cid, agent=agent, round=round_, spec_version=spec.version, code=out.code,
                     approach=out.approach, assumptions=out.assumptions,
                     complexity=Complexity(time=out.complexity_time, space=out.complexity_space), usage=usage)


async def blackbox(llm: LLM, agent: str, spec: TaskSpec, iteration: int,
                   meta: Optional[dict[str, Any]] = None, hunt: bool = False,
                   neutral: bool = False, limits: Optional[StageLimits] = None) -> tuple[list[TestCase], bool]:
    """Black-box tests from the spec only (never sees any solution). Returns (tests, ok)."""
    role = _role(llm, agent, neutral)
    n = (limits.max_tests if limits else None) or 20
    out, _ = await llm.call(agent, "blackbox", system_prompt(role, hunt),
                            P.blackbox_prompt(spec, limits.max_tests if limits else None), P.TestsOut,
                            meta={"spec_version": spec.version, **(meta or {})}, **_lim(limits))
    if out is None:
        return [], False
    exc = P.spec_exception(spec)
    return [P.to_testcase(t, agent, Phase.BLACKBOX, None, spec.version, iteration, exc)
            for t in out.tests[:n]], True


async def attack(llm: LLM, agent: str, spec: TaskSpec, targets: list[Candidate], phase: Phase, iteration: int,
                 stage: str = "attack", hunt: bool = False,
                 neutral: bool = False, limits: Optional[StageLimits] = None,
                 failure: Optional[list[str]] = None, dropped: Optional[list[str]] = None
                 ) -> tuple[list[TestCase], dict[str, str], bool]:
    """Targeted tests against anonymized candidates. Returns (tests, label->candidate id, ok).
    ``limits`` (competitions): max_tests / max_tokens / effort, and a focused prompt. ``failure`` receives why the
    call failed, if it did; ``dropped`` receives the reply's unusable tests (the usable ones are kept)."""
    role = _role(llm, agent, neutral)
    names = labels(len(targets))
    mapping = dict(zip(names, (c.id for c in targets), strict=True))
    shown = [(n, c.code) for n, c in zip(names, targets, strict=True)]
    n = (limits.max_tests if limits else None) or 10
    prompt = P.attack_prompt(spec, shown, verify=(phase == Phase.VERIFICATION), hunt=hunt, max_tests=n,
                             focused=limits is not None)
    out, usage = await llm.call(agent, stage, system_prompt(role, hunt), prompt, P.TestsOut,
                                meta={"spec_version": spec.version, "iteration": iteration, "labels": mapping},
                                **_lim(limits))
    if out is None:
        if failure is not None:
            failure.append(usage.failure)
        return [], mapping, False
    if dropped is not None:
        dropped.extend(out.dropped)
    exc = P.spec_exception(spec)
    tests = [P.to_testcase(t, agent, phase, mapping.get(t.target.strip()), spec.version, iteration, exc)
             for t in out.tests[:n]]
    return tests, mapping, True


async def repair_own(llm: LLM, agent: str, spec: TaskSpec, cand: Candidate, failures: list[dict[str, Any]],
                     cid: str, reason: str) -> Optional[Candidate]:
    """An agent may repair its own candidate after the spec changed. None = no change / failed."""
    role = llm.cfg.role(agent).role
    out, usage = await llm.call(agent, "repair_candidate", system_prompt(role),
                                P.repair_own_prompt(spec, cand.code, failures, reason), P.RepairOut,
                                meta={"spec_version": spec.version})
    if out is None or not out.changed or not out.code.strip():
        return None
    return Candidate(id=cid, agent=agent, round=cand.round + 1, spec_version=spec.version, code=out.code,
                     approach=cand.approach, assumptions=cand.assumptions, complexity=cand.complexity,
                     parent_ids=[cand.id], usage=usage, origin="repair", explanation=out.explanation)


async def revise(llm: LLM, agent: str, spec: TaskSpec, cand: Candidate, failures: list[dict[str, Any]],
                 regressions: list[dict[str, Any]], cid: str, round_: int,
                 limits: Optional[StageLimits] = None) -> tuple[Optional[Candidate], str]:
    """Competition: the owner revises its own current version from verified failures.
    Returns (new candidate or None, what happened). A failed call's outcome starts with "call failed"."""
    out, usage = await llm.call(agent, "revise", system_prompt("competitor"),
                                P.revise_prompt(spec, cand.code, failures, regressions, round_), P.RepairOut,
                                meta={"spec_version": spec.version, "iteration": round_}, **_lim(limits))
    if out is None:
        return None, f"call failed: {usage.failure or 'no valid reply'}"
    if not out.changed or not out.code.strip():
        return None, "the agent kept its code unchanged" + (f": {out.explanation}" if out.explanation else "")
    if out.code.strip() == cand.code.strip():
        return None, "the agent returned identical code"
    return Candidate(id=cid, agent=agent, round=round_, spec_version=spec.version, code=out.code,
                     approach=cand.approach, assumptions=cand.assumptions, complexity=cand.complexity,
                     parent_ids=[cand.id], usage=usage, origin="revise", explanation=out.explanation), "revised"


def total_usage(cands: list[Candidate]) -> Usage:
    u = Usage()
    for c in cands:
        u.add(c.usage)
    return u
