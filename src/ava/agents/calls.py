"""Agent steps. They only produce structured data through the LLM layer: they never run code and never
touch run state (the orchestrator merges what they return)."""

from __future__ import annotations

from typing import Any, Optional

from ava.agents import prompts as P
from ava.agents.roles import system_prompt
from ava.llm import LLM
from ava.models import Candidate, Complexity, Phase, TaskSpec, TestCase, Usage


def labels(n: int) -> list[str]:
    """Anonymous labels: Candidate A, Candidate B, ..."""
    return [f"Candidate {chr(ord('A') + i)}" for i in range(n)]


async def solve(llm: LLM, agent: str, spec: TaskSpec, cid: str, round_: int,
                meta: Optional[dict[str, Any]] = None) -> Optional[Candidate]:
    """Independent solution from the spec only."""
    role = llm.cfg.role(agent).role
    out, usage = await llm.call(agent, "solve", system_prompt(role), P.solve_prompt(spec), P.SolveOut,
                                meta={"spec_version": spec.version, **(meta or {})})
    if out is None:
        return None
    return Candidate(id=cid, agent=agent, round=round_, spec_version=spec.version, code=out.code,
                     approach=out.approach, assumptions=out.assumptions,
                     complexity=Complexity(time=out.complexity_time, space=out.complexity_space), usage=usage)


async def blackbox(llm: LLM, agent: str, spec: TaskSpec, iteration: int,
                   meta: Optional[dict[str, Any]] = None, hunt: bool = False) -> tuple[list[TestCase], bool]:
    """Black-box tests from the spec only (never sees any solution). Returns (tests, ok)."""
    role = llm.cfg.role(agent).role
    out, _ = await llm.call(agent, "blackbox", system_prompt(role, hunt), P.blackbox_prompt(spec), P.TestsOut,
                            meta={"spec_version": spec.version, **(meta or {})})
    if out is None:
        return [], False
    return [P.to_testcase(t, agent, Phase.BLACKBOX, None, spec.version, iteration) for t in out.tests[:20]], True


async def attack(llm: LLM, agent: str, spec: TaskSpec, targets: list[Candidate], phase: Phase, iteration: int,
                 stage: str = "attack", hunt: bool = False) -> tuple[list[TestCase], dict[str, str], bool]:
    """Targeted tests against anonymized candidates. Returns (tests, label->candidate id, ok)."""
    role = llm.cfg.role(agent).role
    names = labels(len(targets))
    mapping = dict(zip(names, (c.id for c in targets), strict=True))
    shown = [(n, c.code) for n, c in zip(names, targets, strict=True)]
    prompt = P.attack_prompt(spec, shown, verify=(phase == Phase.VERIFICATION), hunt=hunt)
    out, _ = await llm.call(agent, stage, system_prompt(role, hunt), prompt, P.TestsOut,
                            meta={"spec_version": spec.version, "iteration": iteration, "labels": mapping})
    if out is None:
        return [], mapping, False
    tests = [P.to_testcase(t, agent, phase, mapping.get(t.target.strip()), spec.version, iteration)
             for t in out.tests[:10]]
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


def total_usage(cands: list[Candidate]) -> Usage:
    u = Usage()
    for c in cands:
        u.add(c.usage)
    return u
