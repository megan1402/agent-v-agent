"""Phase 1: the multi-model answer workflow (``ava ask``), mock models only.

Scenario (examples/ask_demo): "is this check-then-act cache thread-safe?" One model wrongly says the GIL makes it
safe; the other is right about the race but its fix holds a global lock during a slow network call. Each criticises
the other, both revise, and an independent judge synthesizes."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from ava.ask import (JUDGE, PEER_SYSTEM, AnswerOut, AskError, AskRun, answer_markdown, answer_prompt, critique_prompt,
                     new_ask_state, worst_case_usd)
from ava.providers.mock import MockProvider
from ava.store import RunStore

from helpers import EXAMPLES, cli, mock_config

DEMO = EXAMPLES / "ask_demo"
REQUEST = (DEMO / "request.md").read_text()
CONTEXT = (DEMO / "context.py").read_text()


def start(tmp: Path, fixtures: Path = DEMO / "mock", rounds: int = 1, budget: float = 2.0,
          agents: tuple[str, ...] = ("builder", "skeptic")) -> tuple[AskRun, MockProvider]:
    cfg = mock_config(max_cost_usd=budget)
    store = RunStore.create(tmp / "runs", "ask")
    state = new_ask_state(store.run_id, REQUEST, CONTEXT, cfg, list(agents), rounds, {"mock": True})
    provider = MockProvider(fixtures)
    return AskRun(state, store, cfg, {"mock": provider}), provider


def reqs(provider: MockProvider, stage: str, agent: str | None = None) -> list:
    return [r for r in provider.requests if r.meta.get("stage") == stage and (agent is None or
                                                                            r.meta.get("agent") == agent)]


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    run, provider = start(tmp_path_factory.mktemp("ask"))
    status = asyncio.run(run.run())
    return run, provider, status


def test_every_model_answers_independently(demo) -> None:
    run, provider, status = demo
    assert status == "done"
    answers = reqs(provider, "ask_answer")
    assert {r.meta["agent"] for r in answers} == {"builder", "skeptic"}
    assert len({r.user for r in answers}) == 1  # identical prompts, no other model's answer in them
    assert all(r.max_tokens == answers[0].max_tokens for r in provider.requests if r.meta["stage"] != "ask_synthesize")


def test_critics_see_the_others_anonymously_and_never_their_own_answer(demo) -> None:
    run, provider, _ = demo
    first = {a: v[0]["answer"] for a, v in run.s["answers"].items()}
    for critic, other in (("builder", "skeptic"), ("skeptic", "builder")):
        (r,) = reqs(provider, "ask_critique", critic)
        assert first[other] in r.user and first[critic] not in r.user
        assert "Response A" in r.user and "builder" not in r.user and "skeptic" not in r.user


def test_critiques_are_attributed_and_every_one_gets_a_reply(demo) -> None:
    crit = demo[0].s["critiques"]
    assert [(c["id"], c["by"], c["target"], c["severity"]) for c in crit] == [
        ("r1c1", "builder", "skeptic", "major"), ("r1c2", "skeptic", "builder", "critical"),
        ("r1c3", "skeptic", "builder", "minor")]
    assert [c["reply"]["decision"] for c in crit] == ["accepted", "accepted", "partly_accepted"]


def test_each_model_revises_only_its_own_answer_from_the_critiques_against_it(demo) -> None:
    run, provider, _ = demo
    (b,) = reqs(provider, "ask_revise", "builder")
    assert "r1c2" in b.user and "r1c3" in b.user and "r1c1" not in b.user
    assert run.s["answers"]["builder"][0]["answer"] in b.user
    assert [len(v) for v in run.s["answers"].values()] == [2, 2]
    assert "per uid" in run.s["answers"]["builder"][-1]["answer"]


def test_the_independent_judge_synthesizes_from_anonymous_final_answers(demo) -> None:
    run, provider, _ = demo
    (j,) = reqs(provider, "ask_synthesize", JUDGE)
    assert all(v[-1]["answer"] in j.user for v in run.s["answers"].values())
    assert "author's reply: accepted" in j.user
    syn = run.s["synthesis"]
    assert syn["labels"] == {"Response A": "builder", "Response B": "skeptic"}
    assert syn["upheld_critiques"] == ["r1c1", "r1c2"]


def test_answer_md_leads_with_the_final_answer_and_says_nothing_was_executed(demo) -> None:
    text = (demo[0].store.root / "answer.md").read_text()
    assert text.startswith("# Final answer") and "_locks_guard" in text
    assert "Disagreements and how they were resolved" in text and "Nothing in this answer was executed" in text
    saved = json.loads((demo[0].store.root / "ask.json").read_text())
    assert saved["status"] == "done" and saved["progress"][-1]["msg"] == "finished: done"


def test_answer_md_cost_includes_the_judge(demo) -> None:
    """Regression (run 20261220-212419_ask): answer.md said $0.1291 while the run had cost $0.1863, because the report
    was written before the judge's call was copied into the saved budget."""
    root = demo[0].store.root
    budget = json.loads((root / "ask.json").read_text())["budget"]
    text = (root / "answer.md").read_text()
    assert f"Cost: ${budget['usage_reported_usd']:.4f} model cost, estimated bill ${budget['billed_usd']:.4f}" in text
    assert f"{budget['tokens_in']} in / {budget['tokens_out']} out tokens" in text


def test_zero_rounds_is_answers_plus_synthesis(tmp_path) -> None:
    run, provider = start(tmp_path, rounds=0)
    assert asyncio.run(run.run()) == "done"
    assert not reqs(provider, "ask_critique") and not reqs(provider, "ask_revise") and reqs(provider,
                                                                                             "ask_synthesize")


def fixtures_with(tmp: Path, **replace: dict) -> Path:
    d = tmp / "fx"
    shutil.copytree(DEMO / "mock", d)
    for name, content in replace.items():
        (d / f"{name}.json").write_text(json.dumps(content))
    return d


def test_a_failed_answer_is_recorded_and_the_rest_continues(tmp_path) -> None:
    run, provider = start(tmp_path, fixtures_with(tmp_path, ask_answer__skeptic={"response": {"__truncated__":
                                                                                               True}}))
    status = asyncio.run(run.run())
    assert status == "done_with_failures"
    assert run.s["incomplete"][0].startswith("skeptic's answer call failed: truncated")
    assert not reqs(provider, "ask_critique")  # one answer left: nobody to critique
    assert run.s["synthesis"] is not None


def test_a_round_runs_for_every_model_or_for_none(tmp_path) -> None:
    run, provider = start(tmp_path)
    one_answer = run.llm.worst_case_usd("builder", PEER_SYSTEM, answer_prompt(REQUEST, CONTEXT), AnswerOut,
                                        run.s["max_tokens"])
    # both answers fit; afterwards two critiques (longer prompts, so larger reservations) do not, while one would
    run.budget_state.max_cost_usd = one_answer * 2 * 1.0001
    status = asyncio.run(run.run())
    assert len(reqs(provider, "ask_answer")) == 2 and not reqs(provider, "ask_critique")
    assert run.s["stop"].startswith("budget: round 1 critiques cannot be paid for every model")
    assert status in ("budget_stopped", "done")
    assert run.budget_state.usage_reported_usd <= run.budget_state.max_cost_usd


def test_bad_requests_are_refused_before_any_call() -> None:
    cfg = mock_config()
    for request, context, agents, rounds in (("", "", ["builder", "skeptic"], 1),
                                             ("x", "y" * 200_000, ["builder", "skeptic"], 1),
                                             ("x", "", ["builder"], 1), ("x", "", ["builder", "skeptic"], 9)):
        with pytest.raises(AskError):
            new_ask_state("r", request, context, cfg, agents, rounds, {})


def test_worst_case_grows_with_rounds_and_uses_the_price_table() -> None:
    from ava.config import load_config
    cfg = load_config(env={})
    w0 = worst_case_usd(cfg, ["deepseek", "gemini"], 0, REQUEST, CONTEXT)
    w1 = worst_case_usd(cfg, ["deepseek", "gemini"], 1, REQUEST, CONTEXT)
    assert 0 < w0 < w1


def test_the_critique_prompt_names_the_allowed_targets() -> None:
    text = critique_prompt("q", "", {"Response A": "a1"})
    assert "exactly one of 'Response A'" in text


def test_cli_ask_mock_and_estimate(tmp_path) -> None:
    r = cli("ask", "--from", str(DEMO / "request.md"), "-c", str(DEMO / "context.py"), "--agents",
            "builder,skeptic", "--mock", "--mock-dir", str(DEMO / "mock"), runs_dir=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "# Final answer" in r.stdout and "finished: done" in r.stdout
    e = cli("ask", "question", "--agents", "deepseek,gemini", "--estimate", "--budget", "0.3", runs_dir=tmp_path)
    assert e.returncode == 0 and "at most $" in e.stdout and "No calls made" in e.stdout
    assert len(list(tmp_path.glob("*_ask"))) == 1  # the estimate made no run


def test_answer_markdown_without_synthesis_returns_the_latest_answers(demo) -> None:
    s = json.loads(json.dumps(demo[0].s))
    s["synthesis"] = None
    s["incomplete"] = ["synthesis call failed: x"]
    text = answer_markdown(s)
    assert text.startswith("# No synthesized answer") and "## builder" in text and "## skeptic" in text
