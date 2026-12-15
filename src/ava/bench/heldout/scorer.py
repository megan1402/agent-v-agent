"""Held-out scoring. Runs only after a run reached a final state (the bench runner enforces it).

Expected outputs come from running the dataset's reference solution through the SAME sandboxed runner
(it is dataset code, still executed as untrusted). Then the run's best candidate is executed on every
hidden input and compared with the same strict judge used everywhere else (floats within tolerance).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ava.bench.heldout import HiddenTask
from ava.execution import ExecLimits, Runner, run_and_judge
from ava.models import (FINAL_STATES, Candidate, ExactOracle, ExecStatus, Phase, ProbeOracle, RaisesOracle,
                        RunState, TaskSpec, TestCase, TestInput)


@dataclass
class HeldoutScore:
    task_id: str
    candidate_id: Optional[str]
    hidden_total: int
    hidden_passed: int
    usable_hidden: int  # hidden inputs on which the reference itself returned a value
    failures: list[str] = field(default_factory=list)

    @property
    def pass_all(self) -> bool:
        return self.usable_hidden > 0 and self.hidden_passed == self.usable_hidden

    @property
    def pass_rate(self) -> float:
        return self.hidden_passed / self.usable_hidden if self.usable_hidden else 0.0


@dataclass
class TestLabel:
    test_id: str
    truly_valid: bool
    accepted: bool


def _ref(task: HiddenTask, contract: bool = False) -> Candidate:
    code = task.reference_with_contract if contract else task.reference
    return Candidate(id="reference", agent="dataset", round=0, spec_version=1, code=code)


async def reference_tests(runner: Runner, task: HiddenTask, spec: TaskSpec, limits: ExecLimits) -> list[TestCase]:
    """Hidden tests with expected outputs computed by the reference solution."""
    probes = [TestCase(author="heldout", phase=Phase.USER, input=TestInput(args=args), oracle=ProbeOracle())
              for args in task.hidden_inputs]
    results = await run_and_judge(runner, _ref(task), probes, spec, 0, limits)
    tests = []
    for p, r in zip(probes, results, strict=True):
        if r.status == ExecStatus.PASSED and r.exception_type is None:
            tests.append(TestCase(author="heldout", phase=Phase.USER, input=p.input,
                                  oracle=ExactOracle(value=r.raw_output)))
    return tests


async def score(runner: Runner, task: HiddenTask, state: RunState, limits: ExecLimits) -> HeldoutScore:
    """Score the run's final best candidate on all hidden inputs."""
    if state.current_state not in FINAL_STATES:
        raise RuntimeError("held-out scoring is only allowed after the run reached a final state")
    spec = state.spec_versions[0]
    hidden = await reference_tests(runner, task, spec, limits)
    if state.best_candidate_id is None:
        return HeldoutScore(task.task_id, None, len(task.hidden_inputs), 0, len(hidden))
    cand = state.candidate(state.best_candidate_id)
    results = await run_and_judge(runner, cand, hidden, spec, 0, limits)
    passed = [r for r in results if r.status == ExecStatus.PASSED]
    failures = [f"{t.input.args!r:.120}: {r.status.value} {r.message[:120]}"
                for t, r in zip(hidden, results, strict=True) if r.status != ExecStatus.PASSED]
    return HeldoutScore(task.task_id, cand.id, len(task.hidden_inputs), len(passed), len(hidden), failures[:10])


async def label_generated_tests(runner: Runner, task: HiddenTask, state: RunState,
                                limits: ExecLimits) -> list[TestLabel]:
    """For every generated exact/raises test: is it truly valid (the reference passes it)? Used for the
    adjudicator's precision/recall. Decided tests only (accepted or rejected).

    The reference runs WITH the dataset's input contract: a test whose input violates the contract (e.g. a
    negative number where the task says positive) is invalid, whatever the bare reference would return."""
    if state.current_state not in FINAL_STATES:
        raise RuntimeError("labelling is only allowed after the run reached a final state")
    tests = [t for t in state.tests if isinstance(t.oracle, (ExactOracle, RaisesOracle))
             and t.status.value in ("accepted", "rejected") and not any(f.startswith("malformed") for f in t.flags)]
    if not tests:
        return []
    results = await run_and_judge(runner, _ref(task, contract=True), tests, state.spec, 0, limits)
    return [TestLabel(t.id, r.status == ExecStatus.PASSED, t.status.value == "accepted")
            for t, r in zip(tests, results, strict=True)]
