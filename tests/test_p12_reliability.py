"""Reliability fixes after the first real-model smoke test (run 20261218-180523_semver_compare), mock models only.

What went wrong in that run, and what each test here pins down:

1. Two of three attack calls spent all 12,000 output tokens on reasoning and returned nothing (twice each): the
   failures were billed but the round still counted as complete.
2. Groq answered two of four adjudication batches with HTTP 429 ("try again in 16s"); the client retried after 1s and
   2s, gave up, and 15 tests were silently treated as "ambiguous" and excluded.
3. The competition declared "converged" after that round, although most of the attacks never happened.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from ava.budget import Budget
from ava.compete import history_markdown
from ava.config import ConfigError, StageLimits, load_config, validate_static
from ava.llm import LLM
from ava.models import BudgetState, RunStateName as S
from ava.providers.mock import MockProvider
from ava.stages import NO_VERDICT

from helpers import EXAMPLES, mock_config, run, start_compete

DEMO = EXAMPLES / "compete_demo"
TRUNCATED = {"response": {"__truncated__": True}}


def demo_copy(tmp_path: Path, **fixtures: dict) -> Path:
    """examples/compete_demo with some fixture files replaced (name without .json -> content)."""
    task = tmp_path / "task"
    shutil.copytree(DEMO, task)
    for name, content in fixtures.items():
        (task / "mock" / f"{name}.json").write_text(json.dumps(content))
    return task


def comp(orch):
    return orch.state.mode["competition"]


def stage_requests(provider, stage, agent=None):
    return [r for r in provider.requests if r.meta.get("stage") == stage
            and (agent is None or r.meta.get("agent") == agent)]


def rate_limited_first_batch() -> dict:
    """The first adjudication call is rate-limited (after the provider's own bounded retries); later ones work."""
    rules = json.loads((DEMO / "mock" / "adjudicate.json").read_text())
    return {"by_call": {"0": {"response": {"__provider_error__": "rate_limited"}}, "default": rules}}


# --------------------------------------------------------------------------- the smoke run's failures, replayed


@pytest.fixture(scope="module")
def replay(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("replay")
    task = demo_copy(tmp, attack__skeptic={"by_iteration": {"1": TRUNCATED, "default": TRUNCATED}},
                     attack__optimizer={"by_iteration": {"1": TRUNCATED, "default": TRUNCATED}},
                     adjudicate=rate_limited_first_batch())
    cfg = mock_config()
    cfg.llm_batch_size = 6  # several batches, as in the real run
    orch, provider = start_compete(task, tmp / "runs", cfg)
    final = run(orch)
    return orch, provider, final


def test_truncated_attacks_are_recorded_as_failed_with_the_reason(replay) -> None:
    orch = replay[0]
    attacks = comp(orch)["rounds"][0]["attacks"]
    assert attacks["builder"]["ok"]
    for agent in ("skeptic", "optimizer"):
        assert not attacks[agent]["ok"]
        assert attacks[agent]["failure"].startswith("truncated: reply cut off at the output limit")
    assert {"attack/skeptic/1", "attack/optimizer/1"} <= set(orch.state.failed_steps)


def test_a_truncated_reply_is_retried_once_asking_for_brevity_not_more_tokens(replay) -> None:
    provider = replay[1]
    first, second = stage_requests(provider, "attack", "skeptic")[:2]
    assert second.max_tokens == first.max_tokens  # the limit is not raised
    assert "cut off at the output limit" in second.user and "fewer items" in second.user


def test_failed_calls_are_paid_for_and_counted(replay) -> None:
    orch, provider = replay[0], replay[1]
    budget = orch.state.budget
    attack = budget.per_stage["attack"]
    truncated = [r for r in stage_requests(provider, "attack") if r.meta["agent"] != "builder"]
    assert attack.failed_calls >= len(truncated) >= 4  # 2 agents x (call + retry) in round 1 alone
    # every truncated attempt was billed for its full output limit
    assert attack.tokens_out >= sum(r.max_tokens for r in truncated)
    assert budget.per_agent["skeptic"].failed_calls >= 2
    total = sum(c.usage_reported_usd for c in budget.per_stage.values())
    assert budget.usage_reported_usd == pytest.approx(total)


def test_rate_limited_adjudication_is_recorded_with_retries_and_explicit_reasons(replay) -> None:
    orch = replay[0]
    adj = orch.state.budget.per_stage["adjudicate"]
    assert adj.failed_calls == 1 and adj.retries == 4 and adj.retry_wait_s > 0
    assert adj.unconfirmed_usd == 0  # a 429 is rejected before processing: not billed
    hit = [t for t in orch.state.tests if any(f.startswith(NO_VERDICT) for f in t.flags)]
    assert hit, "the rate-limited batch's tests must be marked"
    for t in hit:
        reason = next(f for f in t.flags if f.startswith(NO_VERDICT))
        assert "adjudication call failed" in reason and "rate limited (HTTP 429)" in reason
        assert "ambiguous" not in reason


def test_tests_without_a_verdict_are_adjudicated_again_and_never_called_ambiguous(replay) -> None:
    orch = replay[0]
    hit = [t for t in orch.state.tests if any(f.startswith(NO_VERDICT) for f in t.flags)]
    # second attempt (next adjudication pass) succeeded: each now has a real verdict
    assert all(t.status.value in ("accepted", "rejected") for t in hit)
    assert all(t.adjudication is not None and t.adjudication.layer != "trusted" for t in hit)


def test_every_unresolved_test_has_a_reason(replay) -> None:
    for t in replay[0].state.tests:
        if t.status.value == "unresolved":
            assert t.unresolved_reason, t.id


def test_an_incomplete_round_is_not_converged(replay) -> None:
    orch = replay[0]
    r1 = comp(orch)["rounds"][0]
    assert any("attack call failed" in x for x in r1["incomplete"])
    assert any("no adjudicator verdict" in x for x in r1["incomplete"])
    assert comp(orch)["stop"]["reason"] != "converged" and 1 in comp(orch)["stop"]["incomplete_rounds"]
    assert len(comp(orch)["rounds"]) > 1  # the competition went on to another round
    assert replay[2] == S.DONE_WITH_FAILURES and "Incomplete evidence" in orch.state.final_message


def test_history_shows_failures_reasons_and_retries(replay) -> None:
    text = "\n".join(history_markdown(replay[0].state))
    assert "call failed: truncated" in text
    assert "**Incomplete round**" in text
    assert "provider retries" in text and "unusable" in text
    assert "Per-stage limits" in text


# --------------------------------------------------------------------------- infrastructure vs convergence


def test_a_round_with_no_attack_evidence_stops_as_infrastructure_failure(tmp_path) -> None:
    task = demo_copy(tmp_path, attack__builder=TRUNCATED, attack__skeptic=TRUNCATED, attack__optimizer=TRUNCATED)
    orch, provider = start_compete(task, tmp_path / "runs")
    assert run(orch) == S.DONE_WITH_FAILURES
    stop = comp(orch)["stop"]
    assert stop["reason"] == "infrastructure" and "every attack call failed" in stop["detail"]
    assert "not convergence" in orch.state.final_message
    assert not stage_requests(provider, "revise")  # no money spent on revising after a dead round


def test_failed_revision_calls_are_recorded_and_not_counted_as_no_progress(tmp_path) -> None:
    error = {"response": {"__provider_error__": "server_error"}}
    task = demo_copy(tmp_path, revise__builder=error, revise__skeptic=error, revise__optimizer=error)
    cfg = mock_config()
    cfg.competition.patience = 1
    orch, _ = start_compete(task, tmp_path / "runs", cfg)
    run(orch)
    revs = comp(orch)["rounds"][0]["revisions"]
    assert all(v.get("call_failed") and v["outcome"].startswith("call failed: provider error") for v in revs.values())
    assert comp(orch)["stop"]["reason"] != "no_improvement"
    # a server error may have been processed: billed at its worst case as "unconfirmed", counted in the limit
    budget = orch.state.budget
    assert budget.per_stage["revise"].unconfirmed_usd > 0 and budget.unconfirmed_usd > 0
    assert Budget(budget, cfg.prices).committed_usd() >= budget.usage_reported_usd + budget.unconfirmed_usd


# --------------------------------------------------------------------------- per-stage limits


def test_stage_limits_apply_identically_to_every_competitor(tmp_path) -> None:
    cfg = mock_config()
    cfg.competition.attack = StageLimits(max_tokens=3000, effort="low", max_tests=2)
    cfg.competition.solve = StageLimits(max_tokens=5000)
    orch, provider = start_compete(DEMO, tmp_path, cfg)
    run(orch)
    attacks = stage_requests(provider, "attack")
    assert {r.max_tokens for r in attacks} == {3000}
    assert {r.inference.get("effort") for r in attacks} == {"low"}
    assert all("up to 2 targeted tests" in r.user and "stop." in r.user for r in attacks)
    assert {r.max_tokens for r in stage_requests(provider, "solve")} == {5000}
    revise = stage_requests(provider, "revise")
    assert revise and {r.max_tokens for r in revise} == {cfg.agents["builder"].max_tokens}  # not affected
    for rec in comp(orch)["rounds"]:
        assert all(a["proposed"] <= 2 for a in rec["attacks"].values())
    assert comp(orch)["settings"]["limits"]["attack"] == {"max_tokens": 3000, "effort": "low", "max_tests": 2}


def test_stage_limits_are_frozen_at_the_start_for_resume(tmp_path) -> None:
    cfg = mock_config()
    cfg.competition.attack = StageLimits(max_tokens=3000)
    orch, _ = start_compete(DEMO, tmp_path, cfg)
    cfg.competition.attack = StageLimits(max_tokens=9999)  # e.g. ava.toml edited before a resume
    assert orch.stages.limits("attack").max_tokens == 3000


def test_effort_is_not_sent_to_a_provider_without_support_and_that_is_recorded() -> None:
    cfg = mock_config()
    records: list[dict] = []
    llm = LLM(cfg, Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7), cfg.prices),
              {"mock": MockProvider(DEMO / "mock")}, record=lambda s, a, d: records.append(d))
    from ava.agents.prompts import SolveOut

    asyncio.run(llm.call("builder", "solve", "sys", "user", SolveOut, meta={"iteration": 1}, effort="low"))
    assert "not sent" in records[-1]["effort_note"]


@pytest.mark.parametrize("stage,limits,match", [
    ("attack", {"effort": "extreme"}, "effort must be one of"),
    ("attack", {"max_tests": 0}, "max_tests"),
    ("revise", {"max_tokens": 4}, "max_tokens")])
def test_bad_stage_limits_are_refused(stage, limits, match) -> None:
    cfg = load_config(env={})
    setattr(cfg.competition, stage, StageLimits(**limits))
    with pytest.raises(ConfigError, match=match):
        validate_static(cfg)


def test_provider_retry_settings_are_validated() -> None:
    cfg = load_config(env={})
    cfg.providers["groq"].max_retries = 50
    with pytest.raises(ConfigError, match="max_retries"):
        validate_static(cfg)


# --------------------------------------------------------------------------- recording, hidden reasoning, free tier


class _Transport:
    def __init__(self, *bodies):
        self.bodies = list(bodies)

    def __call__(self, url, headers, body, timeout):
        return 200, json.dumps(self.bodies.pop(0)).encode()


def _reply(content: str, usage: dict, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": usage}


SOLVE_JSON = json.dumps({"code": "def f():\n    return 1\n", "approach": "a", "assumptions": [],
                         "complexity_time": "O(1)", "complexity_space": "O(1)"})


def _llm(cfg, transport, provider="deepseek"):
    from ava.providers.openai_compat import OpenAICompatProvider

    prov = OpenAICompatProvider(provider, "https://api.example.test", "k", transport=transport, retry_wait_s=0)
    records: list[dict] = []
    llm = LLM(cfg, Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7), cfg.prices), {provider: prov},
              record=lambda s, a, d: records.append(d))
    return llm, records


def test_a_successful_retry_is_not_logged_with_the_first_attempts_error() -> None:
    # Real run 20261216-014659: Gemini's second attack attempt succeeded but its record still showed the first
    # attempt's "Expecting value: line 1 column 1", so a success looked like a failure.
    from ava.agents.prompts import SolveOut

    usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    llm, records = _llm(load_config(env={}), _Transport(_reply("not json", usage), _reply(SOLVE_JSON, usage)))
    out, _ = asyncio.run(llm.call("builder", "solve", "sys", "user", SolveOut))
    assert out is not None
    assert records[0]["validation_error"] and records[1]["validation_error"] is None


@pytest.mark.parametrize("usage,stop,want_out,want_reasoning,noted", [
    # DeepSeek: reasoning inside completion_tokens and reported; nothing to correct
    ({"prompt_tokens": 3000, "completion_tokens": 9244, "total_tokens": 12244,
      "completion_tokens_details": {"reasoning_tokens": 8064}}, "end_turn", 9244, 8064, False),
    # thinking counted in total_tokens only: added as output
    ({"prompt_tokens": 1394, "completion_tokens": 477, "total_tokens": 13394}, "end_turn", 12000, 11523, True),
    # the real Gemini case: cut off at max_tokens=12000 while reporting 477 output tokens
    ({"prompt_tokens": 1394, "completion_tokens": 477}, "max_tokens", 12000, 11523, True),
])
def test_unreported_output_is_charged(usage, stop, want_out, want_reasoning, noted) -> None:
    from ava.providers.openai_compat import billable_usage

    tin, tout, reasoning, note = billable_usage(usage, stop, 12000)
    assert (tin, tout, reasoning) == (usage["prompt_tokens"], want_out, want_reasoning) and bool(note) == noted


def test_raw_usage_is_kept_in_the_record_for_audit() -> None:
    from ava.agents.prompts import SolveOut

    usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 900}
    llm, records = _llm(load_config(env={}), _Transport(_reply(SOLVE_JSON, usage)), provider="gemini")
    asyncio.run(llm.call("skeptic", "solve", "sys", "user", SolveOut))
    assert records[0]["raw_usage"] == usage and records[0]["tokens_out"] == 800
    assert "total_tokens" in records[0]["usage_note"]


@pytest.mark.parametrize("free", [False, True])
def test_free_tier_calls_add_model_cost_but_no_bill(free: bool) -> None:
    from ava.agents.prompts import SolveOut

    cfg = load_config(env={})
    cfg.providers["gemini"].free_tier = free
    usage = {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}
    llm, _ = _llm(cfg, _Transport(_reply(SOLVE_JSON, usage)), provider="gemini")
    asyncio.run(llm.call("skeptic", "solve", "sys", "user", SolveOut))
    b = llm.budget.state
    price = cfg.prices[cfg.agents["skeptic"].model]
    model_cost = (1000 * price.input_per_mtok + 1000 * price.output_per_mtok) / 1e6
    assert b.usage_reported_usd == pytest.approx(model_cost)  # comparable across tiers
    assert b.per_agent["skeptic"].usage_reported_usd == pytest.approx(model_cost)
    assert b.billed_usd == pytest.approx(0.0 if free else model_cost)
    assert b.per_stage["solve"].billed_usd == pytest.approx(0.0 if free else model_cost)
    # the run budget still counts model cost: a free tier never lets a run exceed its configured limits
    assert llm.budget.committed_usd() == pytest.approx(model_cost)
