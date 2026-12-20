"""Phase 0: fixes for problems seen in the real DeepSeek vs Gemini run (20261218-235211_next_cron_time), mock only.

1. Gemini's first round-2 attack reply had five tests; one left out two fields, and the WHOLE reply was thrown away
   (its correct ``7-7`` test included). The retry was worse.
2. Three of Gemini's "raises" tests left the exception name blank and were rejected as malformed, although the
   spec's trusted tests expect exactly one exception type (ValueError).
3. Both final versions had identical verified results; the seeded tie-break was reported as a win.
4. Adjudication batches ran one by one although they are independent.
"""

from __future__ import annotations

import asyncio
import copy
import json
import shutil

import pytest
from pydantic import ValidationError

from ava.adjudication import llm_adjudicate
from ava.agents import prompts as P
from ava.budget import Budget
from ava.compete import history_markdown
from ava.llm import LLM, strict_schema
from ava.models import BudgetState, Phase, RaisesOracle, RunStateName as S
from ava.providers.mock import MockProvider
from ava.tasks import load_task

from helpers import EXAMPLES, mock_config, run, start_compete

DEMO = EXAMPLES / "compete_demo"
CRON = EXAMPLES / "next_cron_time"


def gen(**over) -> dict:
    item = {"args_json": "[[[1, 5], [1, 2]]]", "kwargs_json": "{}", "oracle_kind": "exact",
            "expected_json": "[[1, 5]]", "exception": "", "property_name": "", "property_param": "",
            "target": "Candidate A", "rationale": "r", "spec_reference": "s"}
    item.update(over)
    return item


# --------------------------------------------------------------------------- 1. keep the usable tests


def test_a_test_missing_fields_that_may_be_empty_is_still_usable() -> None:
    item = gen()
    del item["property_name"], item["property_param"]  # exactly what the real Gemini reply did
    out = P.TestsOut.model_validate({"tests": [gen(), item]})
    assert len(out.tests) == 2 and out.dropped == []


def test_an_unusable_test_is_dropped_and_the_others_are_kept() -> None:
    out = P.TestsOut.model_validate({"tests": [gen(), gen(oracle_kind="nonsense"), gen(expected_json="[[1, 2]]")]})
    assert [t.expected_json for t in out.tests] == ["[[1, 5]]", "[[1, 2]]"]
    assert len(out.dropped) == 1 and out.dropped[0].startswith("test 2: oracle_kind")


def test_a_reply_with_no_usable_test_is_still_invalid() -> None:
    with pytest.raises(ValidationError):
        P.TestsOut.model_validate({"tests": [gen(oracle_kind="nonsense")]})
    with pytest.raises(ValidationError):
        P.TestsOut.model_validate({"nothing": []})


def test_the_schema_sent_to_models_still_requires_every_field() -> None:
    schema = strict_schema(P.TestsOut)
    item = schema["$defs"]["GenTest"]
    assert set(item["required"]) == set(P.GenTest.model_fields) and "default" not in json.dumps(schema)


@pytest.fixture(scope="module")
def partial_reply(tmp_path_factory):
    """compete_demo, but builder's round-1 attack reply has one broken test and one test missing two fields."""
    tmp = tmp_path_factory.mktemp("partial")
    task = tmp / "task"
    shutil.copytree(DEMO, task)
    path = task / "mock" / "attack__builder.json"
    fx = json.loads(path.read_text())
    tests = fx["by_iteration"]["1"]["response"]["tests"]
    expected = len(tests)
    del tests[1]["property_name"], tests[1]["property_param"]
    tests.append({"args_json": "[]", "oracle_kind": "a kind that does not exist"})
    path.write_text(json.dumps(fx))
    cfg = mock_config()
    orch, provider = start_compete(task, tmp / "runs", cfg)
    final = run(orch)
    return orch, provider, final, expected


def test_a_partly_broken_attack_reply_keeps_its_usable_tests(partial_reply) -> None:
    orch, provider, _final, expected = partial_reply
    attack = orch.state.mode["competition"]["rounds"][0]["attacks"]["builder"]
    assert attack["ok"] and attack["proposed"] == expected
    assert len(attack["dropped"]) == 1 and "oracle_kind" in attack["dropped"][0]
    # no retry was needed: one call, recorded with what was left out
    assert len([r for r in provider.requests if r.meta["stage"] == "attack" and r.meta["agent"] == "builder"
                and r.meta["iteration"] == 1]) == 1
    rec = [json.loads(p.read_text()) for p in sorted((orch.store.root / "prompts").glob("*_attack_builder.json"))]
    assert rec[0]["dropped_items"] and rec[0]["validation_error"] is None


def test_the_history_says_which_tests_were_left_out(partial_reply) -> None:
    text = "\n".join(history_markdown(partial_reply[0].state))
    assert "1 unusable test in the reply left out" in text


# --------------------------------------------------------------------------- 2. blank exception name


def test_a_blank_exception_uses_the_one_exception_the_spec_expects() -> None:
    spec = load_task(CRON)
    assert P.spec_exception(spec) == "ValueError"
    t = P.to_testcase(P.GenTest(**gen(args_json='["0 0 31 2 *", "2026-01-01 00:00"]', oracle_kind="raises",
                                      expected_json="")), "skeptic", Phase.ATTACK, None, 1, 2,
                      P.spec_exception(spec))
    assert isinstance(t.oracle, RaisesOracle) and t.oracle.exception == "ValueError"
    assert t.flags and t.flags[0].startswith("exception name was blank: used ValueError")


def test_a_blank_exception_stays_malformed_when_the_spec_does_not_settle_it() -> None:
    spec = load_task(DEMO)  # no trusted test expects an exception
    assert P.spec_exception(spec) is None
    t = P.to_testcase(P.GenTest(**gen(oracle_kind="raises", expected_json="")), "skeptic", Phase.ATTACK, None, 1,
                      2, P.spec_exception(spec))
    assert any(f.startswith("malformed: invalid exception name") for f in t.flags)
    two = load_task(CRON)
    extra = copy.deepcopy(two.trusted_tests[-1])
    extra.oracle = RaisesOracle(exception="TypeError")
    two.trusted_tests.append(extra)
    assert P.spec_exception(two) is None  # two different exception types: no default


def test_a_named_exception_is_never_replaced() -> None:
    t = P.to_testcase(P.GenTest(**gen(oracle_kind="raises", exception="KeyError")), "s", Phase.ATTACK, None, 1, 2,
                      "ValueError")
    assert t.oracle.exception == "KeyError" and not t.flags


# --------------------------------------------------------------------------- 3. ties


def test_identical_verified_results_are_reported_as_a_tie(tmp_path) -> None:
    task = tmp_path / "task"
    shutil.copytree(DEMO, task)
    shutil.copy(task / "mock" / "solve__builder.json", task / "mock" / "solve__skeptic.json")  # same code
    cfg = mock_config()
    cfg.competition.max_rounds = 1
    orch, _ = start_compete(task, tmp_path / "runs", cfg, agents=("builder", "skeptic"))
    run(orch)
    w = orch.state.mode["competition"]["winner"]
    assert sorted(w["tie"]) == ["builder-r0", "skeptic-r0"]
    assert w["reason"].startswith("tie:") and "says nothing about quality" in w["reason"]
    assert "Tie between" in orch.state.final_message and "Winner:" not in orch.state.final_message
    assert "**Tie: " in "\n".join(history_markdown(orch.state))


def test_a_real_difference_is_still_a_win(tmp_path) -> None:
    cfg = mock_config()
    orch, _ = start_compete(DEMO, tmp_path / "runs", cfg)
    assert run(orch) in (S.DONE, S.DONE_WITH_FAILURES)
    w = orch.state.mode["competition"]["winner"]
    assert w["tie"] == [] and "Winner:" in orch.state.final_message


# --------------------------------------------------------------------------- 4. parallel adjudication


class CountingMock(MockProvider):
    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.inflight = self.peak = 0

    async def complete(self, req, caps=None):
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            return await super().complete(req, caps)
        finally:
            self.inflight -= 1


def adjudicate(max_cost: float) -> tuple[CountingMock, dict, Budget]:
    cfg = mock_config()
    spec = load_task(DEMO)
    provider = CountingMock(DEMO / "mock", latency_s=0.05)
    budget = Budget(BudgetState(max_cost_usd=max_cost, max_total_tokens=10_000_000), cfg.prices)
    llm = LLM(cfg, budget, {"mock": provider}, concurrency=4)
    tests = [P.to_testcase(P.GenTest(**gen(args_json=f"[[[1, {i}]]]", expected_json=f"[[1, {i}]]")),
                           "builder", Phase.ATTACK, None, 1, 1) for i in range(2, 8)]
    out = asyncio.run(llm_adjudicate(llm, spec, tests, batch_size=2, seed="s"))
    return provider, out, budget


def test_adjudication_batches_run_concurrently_when_the_budget_can_hold_them() -> None:
    provider, out, _ = adjudicate(100.0)
    assert len(out) == 6 and provider.peak > 1


def test_adjudication_batches_run_one_by_one_when_the_budget_is_tight() -> None:
    cfg = mock_config()
    one_call = 5.0 * cfg.adjudicator.max_tokens / 1e6 + 0.01  # roughly one reservation
    provider, out, budget = adjudicate(one_call * 4)  # fits the calls one by one, not 3 at once with retries
    assert len(out) == 6 and provider.peak == 1
    assert budget.state.reserved_usd == 0
