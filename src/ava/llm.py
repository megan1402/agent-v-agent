"""Structured LLM calls: budget reservation -> provider -> usage settlement -> Pydantic validation.

On a parse/validation failure the call is retried ONCE with the error attached (after a truncated reply: with a
request to reason briefly and return fewer items); if it fails again the step is reported as failed (``None``, with
``usage.failure`` saying why). Every attempt is paid for and recorded. Mock and real providers share this path.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Optional, TypeVar

from pydantic import BaseModel, ValidationError

from ava.budget import Budget, call_cost
from ava.config import AppConfig, ConfigError
from ava.models import Usage
from ava.providers.base import Attempt, LLMRequest, Provider, ProviderError

T = TypeVar("T", bound=BaseModel)
VALIDATE_TIMEOUT_S = 90.0


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON schema with additionalProperties=false and every property required (strict mode)."""
    schema = model.model_json_schema()

    def fix(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("default", None)
            node.pop("title", None)
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"].keys())
            for v in node.values():
                fix(v)
        elif isinstance(node, list):
            for v in node:
                fix(v)

    fix(schema)
    return schema


def extract_json(text: str) -> Any:
    """Parse JSON, tolerating a surrounding markdown code fence."""
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    return json.loads(text)


class LLM:
    """Shared entry point for every LLM call in a run."""

    def __init__(self, cfg: AppConfig, budget: Budget, providers: dict[str, Provider],
                 record: Optional[Callable[[str, str, dict[str, Any]], None]] = None,
                 concurrency: int = 4) -> None:
        self.cfg = cfg
        self.budget = budget
        self.providers = providers
        self.record = record or (lambda stage, agent, data: None)
        self.sem = asyncio.Semaphore(concurrency)
        self.failures: list[str] = []

    def _billed(self, provider: str) -> bool:
        """False only for a configured provider whose key is marked free_tier."""
        conf = self.cfg.providers.get(provider)
        return not (conf is not None and conf.free_tier)

    def _provider(self, provider: str) -> Provider:
        if provider not in self.providers:
            raise ConfigError(f"provider '{provider}' is not initialised")
        return self.providers[provider]

    async def call(self, role_name: str, stage: str, system: str, user: str, out_model: type[T],
                   meta: Optional[dict[str, Any]] = None, agent_label: Optional[str] = None,
                   max_tokens: Optional[int] = None, effort: Optional[str] = None
                   ) -> tuple[Optional[T], Usage]:
        """Make one structured call (plus at most one retry after an unusable reply).

        ``max_tokens`` / ``effort`` override the role's settings for this call (competitions set them per stage,
        identically for every competitor). When no result is usable, ``usage.failure`` says why."""
        role = self.cfg.role(role_name)
        provider = self._provider(role.provider)
        caps = provider.capabilities(role.model, role.capabilities)
        billed = self._billed(role.provider)
        schema = strict_schema(out_model)
        sys_prompt = _system_prompt(system, schema, caps)
        agent = agent_label or role_name
        meta = {**(meta or {}), "stage": stage, "agent": agent}
        limit = max_tokens or role.max_tokens
        inference = dict(role.inference)
        if effort is not None:
            inference["effort"] = effort
        effort_note = None
        if inference.get("effort") and not caps.supports_effort:
            effort_note = f"effort '{inference['effort']}' not sent: provider '{role.provider}' does not support it"
        usage = Usage()
        prompt = user
        last_error = ""
        for attempt in (1, 2):
            last_error = ""  # each attempt is recorded with ITS OWN error (a stale one made successes look failed)
            req = LLMRequest(system=sys_prompt, user=prompt, schema=schema, schema_name=out_model.__name__,
                             max_tokens=limit, model=role.model, inference=inference, meta=meta)
            est_in = _est_in(sys_prompt, prompt)
            reservation = self.budget.reserve(role.model, est_in, limit, stage, agent, billed=billed)
            usage.reserved_usd += reservation.cost_usd
            try:
                async with self.sem:
                    resp = await provider.complete(req, caps)  # type: ignore[call-arg]
            except ProviderError as e:
                unconfirmed = self.budget.record_attempts(reservation, e.attempts, max(0, len(e.attempts) - 1))
                if e.billed_unknown and not any(a.billed_unknown for a in e.attempts):
                    unconfirmed += self.budget.record_attempts(reservation, [_unknown(e)], 0)
                self.budget.release(reservation)
                self.budget.record_failed_call(stage, agent)
                self.record(stage, agent, {"attempt": attempt, "request": _req_dump(req), "error": str(e),
                                           "billed_unknown": e.billed_unknown, "unconfirmed_usd": unconfirmed,
                                           "provider_attempts": [vars(a) for a in e.attempts],
                                           "effort_note": effort_note})
                usage.failure = f"provider error: {e}"[:500]
                self.failures.append(f"{stage}/{agent}: {usage.failure}")
                return None, usage
            except BaseException:
                self.budget.release(reservation)
                raise
            if resp.retried:
                self.budget.record_attempts(reservation, resp.retried, len(resp.retried))
            cost = self.budget.settle(reservation, resp.tokens_in, resp.tokens_out, resp.latency_ms,
                                      resp.reasoning_tokens)
            usage.add(Usage(tokens_in=resp.tokens_in, tokens_out=resp.tokens_out, usage_reported_usd=cost,
                            latency_ms=resp.latency_ms, calls=1))
            parsed: Optional[T] = None
            truncated = resp.stop_reason == "max_tokens"
            try:
                data = extract_json(resp.text)
                if isinstance(data, dict) and data.get("__refusal__"):
                    raise ValueError("model refused the request (stop_reason=refusal)")
                parsed = out_model.model_validate(data)
            except (ValueError, ValidationError) as e:
                last_error = str(e)[:2000]
                if truncated:
                    last_error = (f"reply cut off at the output limit (max_tokens={limit}, "
                                  f"{resp.reasoning_tokens or 'unknown'} reasoning tokens) before usable JSON")
            self.record(stage, agent, {"attempt": attempt, "request": _req_dump(req), "response": resp.text,
                                       "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out,
                                       "reasoning_tokens": resp.reasoning_tokens,
                                       "raw_usage": resp.raw_usage, "usage_note": resp.usage_note or None,
                                       "usage_reported_usd": cost, "reserved_usd": reservation.cost_usd,
                                       "stop_reason": resp.stop_reason, "validation_error": last_error or None,
                                       "provider_retries": [vars(a) for a in resp.retried],
                                       "effort_note": effort_note,
                                       # a usable reply whose unusable items were left out (and why)
                                       "dropped_items": getattr(parsed, "dropped", None) or None})
            if parsed is not None:
                return parsed, usage
            self.budget.record_failed_call(stage, agent)
            if truncated:
                prompt = (f"{user}\n\n---\nYour previous reply was cut off at the output limit before any usable "
                          "JSON was written. Reason briefly, keep every text field short, and return fewer items.")
            else:
                prompt = (f"{user}\n\n---\nYour previous reply could not be used. Validation error:\n{last_error}\n"
                          "Reply again with ONLY a valid JSON object matching the schema.")
        usage.failure = ("truncated: " if truncated else "invalid structured output: ") + last_error[:400]
        self.failures.append(f"{stage}/{agent}: {usage.failure[:200]} (after retry)")
        return None, usage

    def worst_case_usd(self, role_name: str, system: str, user: str, out_model: type[BaseModel],
                       max_tokens: Optional[int] = None) -> float:
        """The reservation ``call`` would make for its first attempt (same estimate, same price)."""
        role = self.cfg.role(role_name)
        caps = self._provider(role.provider).capabilities(role.model, role.capabilities)
        est_in = _est_in(_system_prompt(system, strict_schema(out_model), caps), user)
        return call_cost(self.budget.price(role.model), est_in, max_tokens or role.max_tokens)

    def affords_parallel(self, costs: list[float]) -> bool:
        """True when the run budget can hold every call's reservation at once, with room for one retry each, so
        running them concurrently can never hit a limit that running them one by one would not."""
        b = self.budget
        tokens_ok = b.state.tokens_in + b.state.tokens_out + b.state.reserved_tokens < b.state.max_total_tokens
        return tokens_ok and 2 * sum(costs) <= b.remaining_usd()

    async def validate_model(self, role_name: str) -> None:
        """One minimal request (tiny max_tokens), counted in the budget. Raises ConfigError on failure."""
        role = self.cfg.role(role_name)
        provider = self._provider(role.provider)
        req = LLMRequest(system="Reply with {}.", user="ping", schema={}, schema_name="", max_tokens=16,
                         model=role.model, meta={"stage": "validate", "agent": role_name})
        reservation = self.budget.reserve(role.model, 20, 16, "validate", role_name,
                                          billed=self._billed(role.provider))
        caps = provider.capabilities(role.model, {"structured_output": "prompt", "supports_effort": False})
        try:
            resp = await asyncio.wait_for(provider.complete(req, caps), VALIDATE_TIMEOUT_S)  # type: ignore[call-arg]
        except asyncio.TimeoutError as e:
            self.budget.settle(reservation, 20, 16, VALIDATE_TIMEOUT_S * 1000)  # may still be billed: worst case
            raise ConfigError(f"[{role_name}] {role.provider}:{role.model} did not answer a one-word request within "
                              f"{VALIDATE_TIMEOUT_S:.0f}s; the provider is overloaded or the model is wrong") from e
        except ProviderError as e:
            self.budget.release(reservation)
            raise ConfigError(f"[{role_name}] validation call to {role.provider}:{role.model} failed: {e}") from e
        self.budget.settle(reservation, resp.tokens_in, resp.tokens_out, resp.latency_ms)


def _system_prompt(system: str, schema: dict[str, Any], caps: Any) -> str:
    if caps.structured_output == "json_schema":
        return system
    return (system + "\n\nRespond with ONLY one JSON object (no prose, no code fence) that matches "
            f"this JSON schema:\n{json.dumps(schema)}")


def _est_in(system: str, user: str) -> int:
    """Estimated input tokens of a call: the reservation and every affordability check use this one figure."""
    return (len(system) + len(user)) // 3 + 50


def _unknown(e: ProviderError) -> Attempt:
    return Attempt(0, str(e)[:200], billed_unknown=True)


def _req_dump(req: LLMRequest) -> dict[str, Any]:
    return {"model": req.model, "max_tokens": req.max_tokens, "inference": req.inference,
            "schema_name": req.schema_name, "system": req.system, "user": req.user}
