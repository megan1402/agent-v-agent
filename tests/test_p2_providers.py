"""Phase 2: providers, capability flags, structured output + retry, budget reservations, generation."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from ava.budget import Budget, BudgetExceeded, NoPrice
from ava.config import ConfigError, Price, load_config, read_dotenv, validate_for_real_run
from ava.llm import LLM, strict_schema
from ava.models import BudgetState, RunStateName
from ava.agents.prompts import AdjudicateOut, SolveOut, TestsOut
from ava.providers.anthropic import AnthropicProvider
from ava.providers.base import Capabilities, LLMRequest, ProviderError
from ava.providers.mock import MockProvider

from helpers import EXAMPLES, cli, mock_config, run, start

PRICES = {"mock": Price(input_per_mtok=1.0, output_per_mtok=5.0)}


def llm_with(provider, cfg=None, max_cost=1.0, max_tokens_total=10_000_000):
    cfg = cfg or mock_config()
    budget = Budget(BudgetState(max_cost_usd=max_cost, max_total_tokens=max_tokens_total), cfg.prices)
    return LLM(cfg, budget, {"mock": provider}, concurrency=50), budget


def write_fixture(d: Path, name: str, data) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(data))


# --------------------------------------------------------------------------- budget


def test_concurrent_calls_cannot_exceed_budget_together(tmp_path: Path) -> None:
    write_fixture(tmp_path, "solve.json", {"response": {"code": "x", "approach": "", "assumptions": [],
                                                        "complexity_time": "", "complexity_space": ""}})
    provider = MockProvider(tmp_path, latency_s=0.2)
    cfg = mock_config()
    cfg.agents["builder"].max_tokens = 10_000  # reservation ~ $0.05 + input
    llm, budget = llm_with(provider, cfg, max_cost=0.16)

    async def go():
        return await asyncio.gather(*(llm.call("builder", "solve", "sys", "user", SolveOut) for _ in range(10)),
                                    return_exceptions=True)

    results = asyncio.run(go())
    dispatched = len(provider.requests)
    refused = sum(isinstance(r, BudgetExceeded) for r in results)
    assert dispatched == 3 and refused == 7  # only what fits was dispatched, concurrently
    assert budget.state.usage_reported_usd <= 0.16
    assert budget.state.reserved_usd == pytest.approx(0.0)  # all reservations released
    assert budget.state.total_reserved_usd > budget.state.usage_reported_usd


def test_token_budget_and_missing_price() -> None:
    b = Budget(BudgetState(max_cost_usd=100, max_total_tokens=1000), PRICES)
    b.reserve("mock", 100, 800, "s", "a")
    with pytest.raises(BudgetExceeded):
        b.reserve("mock", 100, 200, "s", "a")
    with pytest.raises(NoPrice):
        b.reserve("unpriced-model", 1, 1, "s", "a")


def test_settle_records_per_stage_and_agent() -> None:
    b = Budget(BudgetState(max_cost_usd=10, max_total_tokens=10**9), PRICES)
    r = b.reserve("mock", 1000, 1000, "solve", "builder")
    cost = b.settle(r, 1000, 200, 12.0)
    assert cost == pytest.approx(1000 / 1e6 + 200 * 5 / 1e6)
    assert b.state.per_stage["solve"].tokens_out == 200 and b.state.per_agent["builder"].calls == 1
    assert b.state.reserved_usd == 0


# --------------------------------------------------------------------------- structured output + retry


def test_invalid_output_is_retried_once_with_error(tmp_path: Path) -> None:
    good = {"code": "def f(): pass", "approach": "a", "assumptions": [], "complexity_time": "", "complexity_space": ""}
    write_fixture(tmp_path, "solve.json", {"responses": ["not json at all", good]})
    provider = MockProvider(tmp_path)
    llm, _ = llm_with(provider)
    out, usage = asyncio.run(llm.call("builder", "solve", "sys", "user", SolveOut))
    assert out is not None and out.code == "def f(): pass"
    assert len(provider.requests) == 2 and "Validation error" in provider.requests[1].user
    assert usage.calls == 2


def test_twice_invalid_output_marks_step_failed(tmp_path: Path) -> None:
    write_fixture(tmp_path, "solve.json", {"responses": ["{}", {"code": 3}]})
    llm, _ = llm_with(MockProvider(tmp_path))
    out, _ = asyncio.run(llm.call("builder", "solve", "sys", "user", SolveOut))
    assert out is None and any("invalid structured output" in f for f in llm.failures)


def test_strict_schema_requires_everything() -> None:
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for model in (SolveOut, TestsOut, AdjudicateOut):
        walk(strict_schema(model))


# --------------------------------------------------------------------------- capability flags


def req(**kw) -> LLMRequest:
    base = dict(system="s", user="u", schema={"type": "object"}, schema_name="X", max_tokens=100, model="m",
                inference={"effort": "low", "temperature": 0.0})
    base.update(kw)
    return LLMRequest(**base)


def test_anthropic_sends_only_supported_parameters() -> None:
    p = AnthropicProvider(api_key="sk-test")
    caps = p.capabilities("m", {})
    params = p.build_params(req(), caps)
    assert params["output_config"] == {"format": {"type": "json_schema", "schema": {"type": "object"}},
                                       "effort": "low"}
    assert "temperature" not in params and "extra_body" not in params
    caps2 = Capabilities(supports_temperature=True, supports_effort=False, structured_output="prompt")
    params2 = p.build_params(req(), caps2)
    assert "output_config" not in params2 and params2["extra_body"] == {"temperature": 0.0}


def test_prompt_mode_puts_schema_in_system_prompt(tmp_path: Path) -> None:
    good = {"code": "x", "approach": "", "assumptions": [], "complexity_time": "", "complexity_space": ""}
    write_fixture(tmp_path, "solve.json", {"response": good})
    provider = MockProvider(tmp_path)
    llm, _ = llm_with(provider)
    asyncio.run(llm.call("builder", "solve", "sys", "user", SolveOut))
    assert "JSON schema" in provider.requests[0].system


# --------------------------------------------------------------------------- config


def test_env_overrides_models() -> None:
    cfg = load_config(env={"AVA_MODEL": "model-all", "AVA_MODEL_SKEPTIC": "model-skeptic"})
    assert cfg.agents["builder"].model == "model-all"
    assert cfg.agents["skeptic"].model == "model-skeptic"
    assert cfg.adjudicator.model == "model-all"


def test_real_run_validation_names_the_bad_setting(monkeypatch) -> None:
    monkeypatch.setattr("ava.config.api_key", lambda: "sk-test")
    cfg = load_config(env={"AVA_MODEL_SKEPTIC": "no-such-priced-model"})
    with pytest.raises(ConfigError, match=r"\[skeptic\].*no-such-priced-model.*prices"):
        validate_for_real_run(cfg, ["builder", "skeptic"])
    monkeypatch.setattr("ava.config.api_key", lambda: None)
    cfg = load_config(env={})
    cfg.agents["builder"].provider, cfg.agents["builder"].model = "anthropic", "claude-opus-5-5"
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        validate_for_real_run(cfg, ["builder"])


def test_validation_call_failure_is_config_error() -> None:
    class Broken:
        name = "mock"

        def capabilities(self, model, overrides):
            return Capabilities()

        async def complete(self, req, caps=None):
            raise ProviderError("model 'x' not found")

    llm, budget = llm_with(Broken())
    with pytest.raises(ConfigError, match=r"\[builder\] validation call"):
        asyncio.run(llm.validate_model("builder"))
    assert budget.state.reserved_usd == 0


def test_dotenv_parser(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    p.write_text("# c\nexport ANTHROPIC_API_KEY='abc'\nX = \"y z\"\nBAD\n")
    assert read_dotenv(p) == {"ANTHROPIC_API_KEY": "abc", "X": "y z"}


# --------------------------------------------------------------------------- generation


def test_generation_is_concurrent_and_blackbox_never_sees_solutions(tmp_path: Path) -> None:
    orch, provider = start(EXAMPLES / "parse_duration", tmp_path)
    provider.latency_s = 0.3
    t0 = time.monotonic()
    asyncio.run(orch.stages.generate())
    assert time.monotonic() - t0 < 0.9  # 4 calls of 0.3s ran concurrently
    stages = sorted((r.meta["stage"], r.meta["agent"]) for r in provider.requests)
    assert stages == [("blackbox", "builder"), ("blackbox", "skeptic"), ("solve", "builder"), ("solve", "skeptic")]
    codes = [c.code for c in orch.state.candidates]
    for r in provider.requests:
        if r.meta["stage"] == "blackbox":
            assert all(code.strip()[:60] not in r.user for code in codes)


def test_attack_sees_only_other_candidates_anonymized(tmp_path: Path) -> None:
    orch, provider = start(EXAMPLES / "parse_duration", tmp_path)
    asyncio.run(orch.stages.generate())
    asyncio.run(orch.stages.attack())
    by_agent = {r.meta["agent"]: r for r in provider.requests if r.meta["stage"] == "attack"}
    builder_code = orch.state.candidate("builder-r0").code
    skeptic_code = orch.state.candidate("skeptic-r0").code
    assert "Candidate A" in by_agent["builder"].user
    assert skeptic_code.strip() in by_agent["builder"].user and builder_code.strip() not in by_agent["builder"].user
    assert "skeptic" not in by_agent["builder"].user.lower().replace("skeptic_", "")


def test_mock_run_reaches_evaluate_with_matrix(tmp_path: Path) -> None:
    proc = cli("run", "examples/parse_duration", "--mock", "--unsafe-local", "--non-interactive", runs_dir=tmp_path)
    assert proc.returncode in (0, 1), proc.stdout + proc.stderr
    assert "Evaluation matrix" in proc.stdout
    assert "[EVALUATE]" in proc.stdout or "-> EVALUATE" in proc.stdout
    assert "NOT a sandbox" in proc.stdout


def test_fewer_than_two_candidates_fails_cleanly(tmp_path: Path) -> None:
    fx = tmp_path / "fx"
    src = EXAMPLES / "parse_duration" / "mock"
    fx.mkdir()
    for f in src.iterdir():
        (fx / f.name).write_bytes(f.read_bytes())
    (fx / "solve__skeptic.json").write_text(json.dumps({"responses": ["garbage", "garbage"]}))
    orch, _ = start(EXAMPLES / "parse_duration", tmp_path / "runs", fixtures=fx)
    assert run(orch) == RunStateName.FAILED
    assert "at least 2" in orch.state.final_message
    assert "solve/skeptic" in orch.state.failed_steps
