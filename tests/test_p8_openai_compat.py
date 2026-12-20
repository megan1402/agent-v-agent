"""OpenAI-compatible providers (DeepSeek, Gemini, Groq): request shape, parsing, errors, config. No network."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ava.agents.prompts import SolveOut
from ava.budget import Budget
from ava.config import ConfigError, apply_mock, load_config, validate_for_real_run
from ava.llm import LLM
from ava.models import BudgetState
from ava.providers import build_providers
from ava.providers.base import Capabilities, LLMRequest, ProviderError
from ava.providers.openai_compat import OpenAICompatProvider

SOLVE = {"code": "def f():\n    return 1", "approach": "a", "assumptions": [], "complexity_time": "O(1)",
         "complexity_space": "O(1)"}


class FakeTransport:
    """Replays (status, body) pairs and records every request."""

    def __init__(self, *replies: tuple[int, object]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, str], dict]] = []

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, headers, json.loads(body)))
        status, payload = self.replies.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def ok(content: str, usage: dict | None = None, finish: str = "stop") -> tuple[int, dict]:
    body: dict = {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]}
    if usage is not False:
        body["usage"] = usage or {"prompt_tokens": 100, "completion_tokens": 40}
    return 200, body


def provider(transport, **kw) -> OpenAICompatProvider:
    return OpenAICompatProvider("deepseek", "https://api.example.test/v1/", "sk-secret", transport=transport,
                                retry_wait_s=0, **kw)


def req(**kw) -> LLMRequest:
    base = dict(system="sys", user="user", schema={"type": "object"}, schema_name="SolveOut", max_tokens=500,
                model="m-1", inference={"effort": "low", "temperature": 0.0})
    base.update(kw)
    return LLMRequest(**base)


# --------------------------------------------------------------------------- request shape


def test_request_goes_to_chat_completions_with_bearer_key() -> None:
    t = FakeTransport(ok("{}"))
    asyncio.run(provider(t).complete(req()))
    url, headers, body = t.calls[0]
    assert url == "https://api.example.test/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-secret"
    assert body["model"] == "m-1" and body["max_tokens"] == 500
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}]


def test_structured_output_modes() -> None:
    p = provider(FakeTransport())
    caps = p.capabilities("m", {})
    assert caps.structured_output == "json_object"
    assert p.build_body(req(), caps)["response_format"] == {"type": "json_object"}
    strict = p.build_body(req(), Capabilities(structured_output="json_schema"))["response_format"]
    assert strict["type"] == "json_schema" and strict["json_schema"]["schema"] == {"type": "object"}
    assert strict["json_schema"]["strict"] is True and strict["json_schema"]["name"] == "SolveOut"
    assert "response_format" not in p.build_body(req(), Capabilities(structured_output="prompt"))
    assert "response_format" not in p.build_body(req(schema={}), caps)  # validation ping


def test_only_supported_parameters_are_sent() -> None:
    p = provider(FakeTransport())
    body = p.build_body(req(), p.capabilities("m", {}))
    assert "reasoning_effort" not in body and "temperature" not in body
    body = p.build_body(req(), p.capabilities("m", {"supports_effort": True, "supports_temperature": True}))
    assert body["reasoning_effort"] == "low" and body["temperature"] == 0.0


def test_provider_defaults_then_role_overrides() -> None:
    p = provider(FakeTransport(), defaults={"structured_output": "prompt", "supports_effort": True})
    assert p.capabilities("m", {}).structured_output == "prompt"
    assert p.capabilities("m", {"structured_output": "json_schema"}).structured_output == "json_schema"
    assert p.capabilities("m", {}).supports_effort is True


# --------------------------------------------------------------------------- responses


def test_parses_text_usage_and_stop_reason() -> None:
    t = FakeTransport(ok('  {"a": 1}\n', {"prompt_tokens": 123, "completion_tokens": 45}))
    resp = asyncio.run(provider(t).complete(req()))
    assert resp.text == '{"a": 1}' and resp.tokens_in == 123 and resp.tokens_out == 45
    assert resp.stop_reason == "end_turn" and not resp.usage_note


def test_a_reply_cut_off_by_the_limit_is_charged_the_whole_limit() -> None:
    # finish_reason "length" means the output limit (500) was spent; reporting 45 means 455 went unreported
    # (real case: Gemini's hidden thinking tokens). Charging only 45 would under-count the bill.
    t = FakeTransport(ok('  {"a": 1}\n', {"prompt_tokens": 123, "completion_tokens": 45}, finish="length"))
    resp = asyncio.run(provider(t).complete(req(max_tokens=500)))
    assert resp.stop_reason == "max_tokens" and resp.tokens_in == 123 and resp.tokens_out == 500
    assert resp.reasoning_tokens == 455 and "charged the full limit" in resp.usage_note


def test_content_filter_becomes_refusal() -> None:
    resp = asyncio.run(provider(FakeTransport(ok("", finish="content_filter"))).complete(req()))
    assert json.loads(resp.text) == {"__refusal__": True}


def test_missing_usage_charges_the_worst_case() -> None:
    resp = asyncio.run(provider(FakeTransport(ok("{}", usage=False))).complete(req(max_tokens=777)))
    assert resp.tokens_out == 777 and resp.tokens_in > 0


def test_retries_rate_limits_and_server_errors_then_succeeds() -> None:
    t = FakeTransport((429, {"error": "slow down"}), (503, b"busy"), ok("{}"))
    resp = asyncio.run(provider(t).complete(req()))
    assert len(t.calls) == 3 and resp.text == "{}"


def test_gives_up_after_retries() -> None:
    # A 429 is rejected before processing, so it is not billed (billed_unknown False); every attempt is recorded.
    t = FakeTransport(*[(429, b"no")] * 3)
    with pytest.raises(ProviderError, match="rate limited") as e:
        asyncio.run(provider(t, max_retries=2).complete(req()))
    assert not e.value.billed_unknown and len(t.calls) == 3
    assert [a.status for a in e.value.attempts] == [429, 429, 429] and "gave up after 3" in str(e.value)


def test_server_errors_that_may_have_been_processed_are_billed_unknown() -> None:
    t = FakeTransport(*[(502, b"bad gateway")] * 2)
    with pytest.raises(ProviderError) as e:
        asyncio.run(provider(t, max_retries=1).complete(req()))
    assert e.value.billed_unknown and all(a.billed_unknown for a in e.value.attempts)


def test_connection_errors_are_retried_then_reported() -> None:
    t = FakeTransport(*[(0, OSError("network down"))] * 3)
    with pytest.raises(ProviderError, match="connection error") as e:
        asyncio.run(provider(t, max_retries=2).complete(req()))
    assert e.value.billed_unknown and len(e.value.attempts) == 3 and len(t.calls) == 3


# --------------------------------------------------------------------------- rate limits (smoke run 20261218-180523)

GROQ_429 = (b'{"error":{"message":"Rate limit reached for model `openai/gpt-oss-120b` in organization `org_x` '
            b'service tier `on_demand` on tokens per minute (TPM): Limit 8000, Used 5267, Requested 4874. Please '
            b'try again in 16.0575s. Need more tokens?","type":"tokens","code":"rate_limit_exceeded"}}')


@pytest.mark.parametrize("headers,body,want", [
    ({}, GROQ_429, 16.0575), ({}, b"Please try again in 1m2.5s.", 62.5), ({}, b"try again in 350ms", 0.35),
    ({"retry-after": "7"}, b"", 7.0), ({}, b"slow down", None)])
def test_wait_hint_is_read_from_header_or_message(headers, body, want) -> None:
    from ava.providers.openai_compat import wait_hint_s

    got = wait_hint_s(headers, body)
    assert got == (pytest.approx(want) if want is not None else None)


def test_rate_limited_call_waits_as_asked_then_succeeds() -> None:
    # The real failure: Groq answered 429 "try again in 16.0575s" and the old code retried after 1s and 2s.
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    t = FakeTransport((429, GROQ_429), (429, GROQ_429), ok("{}"))
    resp = asyncio.run(provider(t, sleep=sleep).complete(req()))
    assert resp.text == "{}" and len(t.calls) == 3
    assert waits == [pytest.approx(16.5575), pytest.approx(16.5575)]
    assert [a.status for a in resp.retried] == [429, 429] and not any(a.billed_unknown for a in resp.retried)


def test_backoff_without_a_hint_is_exponential_and_bounded() -> None:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    t = FakeTransport(*[(503, b"busy")] * 5)
    prov = OpenAICompatProvider("x", "https://api.example.test", "k", transport=t, retry_wait_s=2.0,
                                max_retries=4, max_retry_wait_s=10.0, sleep=sleep)
    with pytest.raises(ProviderError, match="gave up after 5"):
        asyncio.run(prov.complete(req()))
    assert waits == [2.0, 4.0, 8.0, 10.0] and len(t.calls) == 5


def test_a_requested_wait_beyond_the_limit_ends_the_call_at_once() -> None:
    t = FakeTransport((429, b"Please try again in 5m0s."), ok("{}"))
    with pytest.raises(ProviderError, match="asked to wait 300s") as e:
        asyncio.run(provider(t, max_retry_wait_s=60.0).complete(req()))
    assert len(t.calls) == 1 and len(e.value.attempts) == 1


def test_reasoning_tokens_are_read_from_usage() -> None:
    usage = {"prompt_tokens": 10, "completion_tokens": 900, "completion_tokens_details": {"reasoning_tokens": 800}}
    resp = asyncio.run(provider(FakeTransport(ok("{}", usage))).complete(req()))
    assert resp.tokens_out == 900 and resp.reasoning_tokens == 800


@pytest.mark.parametrize("status,match", [(401, "authentication failed"), (404, "not found"),
                                          (400, "bad request")])
def test_client_errors_are_not_retried_and_do_not_leak_the_key(status: int, match: str) -> None:
    t = FakeTransport((status, {"error": {"message": "nope"}}))
    with pytest.raises(ProviderError, match=match) as e:
        asyncio.run(provider(t).complete(req()))
    assert len(t.calls) == 1 and "sk-secret" not in str(e.value)


def test_unexpected_body_is_a_provider_error() -> None:
    with pytest.raises(ProviderError, match="unexpected response shape"):
        asyncio.run(provider(FakeTransport((200, {"nope": 1}))).complete(req()))


def test_plain_http_base_url_is_refused() -> None:
    with pytest.raises(ValueError, match="https"):
        OpenAICompatProvider("x", "http://api.example.test", "k")


# --------------------------------------------------------------------------- through the LLM layer


def test_structured_call_puts_schema_in_prompt_and_settles_cost() -> None:
    cfg = load_config(env={})
    t = FakeTransport(ok("```json\n" + json.dumps(SOLVE) + "\n```", {"prompt_tokens": 1000, "completion_tokens": 500}))
    prov = OpenAICompatProvider("deepseek", "https://api.example.test", "k", transport=t, retry_wait_s=0)
    budget = Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7), cfg.prices)
    llm = LLM(cfg, budget, {"deepseek": prov})
    out, usage = asyncio.run(llm.call("deepseek", "solve", "sys", "user", SolveOut))
    assert out is not None and out.code == SOLVE["code"]
    body = t.calls[0][2]
    assert body["response_format"] == {"type": "json_object"}
    assert "JSON schema" in body["messages"][0]["content"]
    price = cfg.prices["deepseek-flash"]
    assert usage.usage_reported_usd == pytest.approx((1000 * price.input_per_mtok + 500 * price.output_per_mtok) / 1e6)


def test_invalid_json_is_retried_once_with_the_error() -> None:
    cfg = load_config(env={})
    t = FakeTransport(ok("not json"), ok(json.dumps(SOLVE)))
    prov = OpenAICompatProvider("deepseek", "https://api.example.test", "k", transport=t, retry_wait_s=0)
    llm = LLM(cfg, Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7), cfg.prices), {"deepseek": prov})
    out, _ = asyncio.run(llm.call("deepseek", "solve", "sys", "user", SolveOut))
    assert out is not None and "could not be used" in t.calls[1][2]["messages"][1]["content"]


# --------------------------------------------------------------------------- config


def test_default_config_needs_no_anthropic_key(monkeypatch) -> None:
    for k in ("DEEPSEEK_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(k, "test-key")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("ava.config.read_dotenv", lambda path: {})
    cfg = load_config(env={})
    roles = ["deepseek", "gemini", "gpt_oss", "adjudicator", "synthesizer"]
    assert "anthropic" not in {cfg.role(r).provider for r in roles}
    validate_for_real_run(cfg, roles)
    providers = build_providers(cfg, roles)
    assert set(providers) == {"deepseek", "gemini", "groq"}
    assert all(isinstance(p, OpenAICompatProvider) for p in providers.values())
    assert providers["gemini"].capabilities("m", {}).structured_output == "prompt"


def test_every_configured_model_is_complete_and_the_demo_uses_no_real_names() -> None:
    cfg = load_config(env={})
    assert set(cfg.default_agents) <= set(cfg.agents)
    for agent in cfg.agents.values():
        assert agent.model and cfg.price(agent.model) is not None, agent.name
        assert agent.role in ("builder", "skeptic", "optimizer"), agent.name
    real = set(cfg.agents)
    apply_mock(cfg)
    assert not real & set(cfg.agents) and set(cfg.default_agents) <= set(cfg.agents)
    assert all(a.provider == "mock" for a in cfg.agents.values())


def test_the_benchmark_takes_its_models_from_the_configuration() -> None:
    from ava.bench.configs import CONFIGS

    cfg = load_config(env={})
    assert CONFIGS["B1"].with_agents(cfg.default_agents).agents == ("deepseek",)
    assert CONFIGS["C4"].with_agents(cfg.default_agents).agents == ("deepseek", "gemini")
    with pytest.raises(ValueError, match="needs 2 models"):
        CONFIGS["C4"].with_agents(["deepseek"])


def test_default_judge_is_not_a_competitor_and_not_on_groq() -> None:
    """Regression (run 20261220-210946_ask): the judge was also the optimizer's model, and its synthesis request was
    refused with HTTP 413 because Groq's free tier allows only 8,000 tokens per minute."""
    cfg = load_config(env={})
    judge = cfg.adjudicator
    assert judge.provider != "groq"
    assert (judge.provider, judge.model) not in {(r.provider, r.model) for r in cfg.agents.values()}


def test_missing_provider_key_names_the_variable(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("ava.config.read_dotenv", lambda path: {})
    with pytest.raises(ConfigError, match=r"\[gemini\] GEMINI_API_KEY is not set"):
        validate_for_real_run(load_config(env={}), ["gemini"])


def _write_config(tmp_path: Path, extra: str) -> Path:
    base = (Path(__file__).resolve().parents[1] / "ava.toml").read_text()
    path = tmp_path / "ava.toml"
    path.write_text(base + extra)
    return path


def test_config_refuses_plain_http_endpoints(tmp_path: Path) -> None:
    path = _write_config(tmp_path, '\n[providers.local]\nbase_url = "http://x.test"\nkey_env = "K"\n')
    with pytest.raises(ConfigError, match=r"providers\.local.*https"):
        load_config(path, env={})


def test_config_refuses_builtin_names_and_unknown_providers(tmp_path: Path) -> None:
    path = _write_config(tmp_path, '\n[providers.mock]\nbase_url = "https://x.test"\nkey_env = "K"\n')
    with pytest.raises(ConfigError, match="built-in"):
        load_config(path, env={})
    path = _write_config(tmp_path, "")
    path.write_text(path.read_text().replace('provider = "gemini"', 'provider = "nowhere"'))
    with pytest.raises(ConfigError, match="provider 'nowhere' is unknown"):
        load_config(path, env={})


def test_tls_context_verifies_certificates() -> None:
    # Regression: python.org's macOS Python has no CA bundle, so real calls failed with
    # "unable to get local issuer certificate". The context must load a trust store and keep verifying.
    import ssl

    from ava.providers.openai_compat import tls_context

    ctx = tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_requests_send_a_user_agent() -> None:
    # Regression: Groq's firewall answered urllib's default "Python-urllib" agent with 403 / Cloudflare 1010.
    t = FakeTransport(ok("{}"))
    asyncio.run(provider(t).complete(req()))
    assert not t.calls[0][1]["User-Agent"].startswith("Python-urllib")


def test_firewall_block_is_not_reported_as_a_bad_key() -> None:
    t = FakeTransport((403, b"error code: 1010"))
    with pytest.raises(ProviderError, match="firewall") as e:
        asyncio.run(provider(t).complete(req()))
    assert "API key" not in str(e.value)


def test_validation_ping_times_out(monkeypatch) -> None:
    # Regression: a slow provider held a real run at the validation step for minutes with no output.
    import ava.llm as llm_mod

    monkeypatch.setattr(llm_mod, "VALIDATE_TIMEOUT_S", 0.2)

    class Slow:
        name = "deepseek"

        def capabilities(self, model, overrides):
            return Capabilities(structured_output="prompt")

        async def complete(self, req, caps=None):
            await asyncio.sleep(5)

    cfg = load_config(env={})
    llm = LLM(cfg, Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7), cfg.prices), {"deepseek": Slow()})
    with pytest.raises(ConfigError, match="did not answer"):
        asyncio.run(llm.validate_model("deepseek"))
