"""The next_cron_time task for the second real-model competition: precise spec, an independently validated reference
implementation and hidden tests the agents never see. No LLM calls."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

from ava.agents.prompts import attack_prompt, blackbox_prompt, render_spec, solve_prompt
from ava.execution import ExecLimits, LocalRunner, run_and_judge
from ava.models import Candidate, ExecStatus, RunState
from ava.tasks import load_task

from helpers import EXAMPLES

TASK = EXAMPLES / "next_cron_time"
HIDDEN = TASK / "hidden"
ROOT = Path(__file__).resolve().parents[1]


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reference = _module("cron_reference", HIDDEN / "reference.py")
brute = _module("cron_brute_force", HIDDEN / "brute_force.py")
HIDDEN_TESTS = json.loads((HIDDEN / "hidden_tests.json").read_text())
sys.path.insert(0, str(ROOT / "scripts"))
import score_hidden  # noqa: E402


def outcome(fn, args):
    try:
        return {"expect": fn(*args)}
    except ValueError:
        return {"raises": "ValueError"}


def test_task_loads_with_precise_trusted_examples() -> None:
    spec = load_task(TASK)
    assert spec.function_name == "next_cron_time" and spec.performance.max_ms_per_call == 1000
    assert len(spec.trusted_tests) == 6


def test_reference_passes_every_trusted_and_hidden_test_in_the_executor() -> None:
    spec = load_task(TASK)
    ref = Candidate(id="reference", agent="task", round=0, spec_version=1, code=(HIDDEN / "reference.py").read_text())
    tests = spec.trusted_tests + score_hidden.hidden_cases(HIDDEN / "hidden_tests.json")
    results = asyncio.run(run_and_judge(LocalRunner(), ref, tests, spec, 0, ExecLimits.for_spec(spec)))
    bad = [(t.input.args, r.status.value, r.message) for t, r in zip(tests, results, strict=True)
           if r.status != ExecStatus.PASSED]
    assert not bad
    assert len(tests) == 6 + len(HIDDEN_TESTS) >= 150


def test_hidden_expected_values_agree_with_the_independent_brute_force() -> None:
    # make_hidden.py also checked 5,000 extra random cases; here every stored hidden test is re-derived by both
    for case in HIDDEN_TESTS:
        want = {k: v for k, v in case.items() if k != "args"}
        assert outcome(reference.next_cron_time, case["args"]) == want, case
        assert outcome(brute.next_cron_time, case["args"]) == want, case


def test_reference_meets_the_performance_requirement_on_the_hardest_inputs() -> None:
    hardest = [("0 0 29 2 *", "2096-03-01 00:00"), ("0 0 30 2 *", "0001-01-01 00:00"),
               ("0 0 31 4,6,9,11 *", "0001-01-01 00:00"), ("59 23 31 12 *", "0001-01-01 00:00"),
               ("0 0 29 2 *", "9996-02-29 00:00")]
    for args in hardest:
        start = time.perf_counter()
        outcome(reference.next_cron_time, args)
        assert time.perf_counter() - start < 0.1, args


def test_hidden_tests_cover_every_category() -> None:
    args = [tuple(c["args"]) for c in HIDDEN_TESTS]
    raises = [c for c in HIDDEN_TESTS if "raises" in c]
    assert len(raises) >= 40 and len(HIDDEN_TESTS) - len(raises) >= 100
    for needle in ("0 0 13 * 5", "0 0 */1 * 1", "0 0 29 2 *", "0 0 30 2 *", "0 9 * * 7", "*  * * * *"):
        assert any(a[0] == needle for a in args), needle
    assert any(a[1].startswith("9999-12-31") for a in args) and any(a[1].startswith("0001") for a in args)


def test_hidden_tests_and_reference_never_reach_an_agent_prompt() -> None:
    spec = load_task(TASK)
    trusted = {tuple(t.input.args) for t in spec.trusted_tests}
    prompts = [render_spec(spec), solve_prompt(spec), blackbox_prompt(spec), attack_prompt(spec, [("A", "x")])]
    ref_code = (HIDDEN / "reference.py").read_text()
    for case in HIDDEN_TESTS:
        if tuple(case["args"]) in trusted or "expect" not in case:
            continue
        expr, after = case["args"]
        assert not any(f'"{expr}"' in p and after in p and case["expect"] in p for p in prompts), case
    assert not any("_RANGES" in p or ref_code[:200] in p for p in prompts)
    assert "hidden" not in json.dumps(spec.model_dump())


def test_score_hidden_scores_every_version_without_touching_the_run(tmp_path) -> None:
    spec = load_task(TASK)
    good = (HIDDEN / "reference.py").read_text()
    # a plausible real bug (not planted in any competitor): treats "*/1" in day fields as unrestricted
    buggy = good.replace('parts[2] != "*", parts[4] != "*"',
                         'not parts[2].startswith("*"), not parts[4].startswith("*")')
    assert buggy != good
    state = RunState(run_id="r", task_id=spec.task_id, task_dir=str(TASK), spec_versions=[spec],
                     candidates=[Candidate(id="a-r0", agent="a", round=0, spec_version=1, code=buggy),
                                 Candidate(id="a-r1", agent="a", round=1, spec_version=1, code=good, origin="revise")],
                     budget={"max_cost_usd": 1, "max_total_tokens": 1})
    tests = score_hidden.hidden_cases(HIDDEN / "hidden_tests.json")
    rows = asyncio.run(score_hidden.score_versions(LocalRunner(), state, tests))
    by = {r["version"]: r for r in rows}
    assert by["a-r1"]["passed"] == by["a-r1"]["total"] == len(tests)
    assert 0 < by["a-r0"]["total"] - by["a-r0"]["passed"] <= 10 and by["a-r0"]["failures"]


@pytest.mark.parametrize("bad", ["*/0 * * * *", "5/10 * * * *", "*  * * * *", "* * * * MON", "٣ * * * *"])
def test_reference_rejects_invalid_expressions(bad: str) -> None:
    with pytest.raises(ValueError):
        reference.next_cron_time(bad, "2026-12-18 10:07")
