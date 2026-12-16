"""Structured LLM calls: budget reservation -> provider -> usage settlement -> Pydantic validation.

On a parse/validation failure the call is retried ONCE with the error attached; if it fails again
the step is reported as failed (``None``). Mock and real providers share this exact path.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Optional, TypeVar

from pydantic import BaseModel, ValidationError

from ava.budget import Budget
from ava.config import AppConfig, ConfigError
from ava.models import Usage
from ava.providers.base import LLMRequest, Provider, ProviderError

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

    def _provider(self, provider: str) -> Provider:
        if provider not in self.providers:
            raise ConfigError(f"provider '{provider}' is not initialised")
        return self.providers[provider]

    async def call(self, role_name: str, stage: str, system: str, user: str, out_model: type[T],
                   meta: Optional[dict[str, Any]] = None, agent_label: Optional[str] = None
                   ) -> tuple[Optional[T], Usage]:
        """Make one structured call (plus at most one validation retry)."""
        role = self.cfg.role(role_name)
        provider = self._provider(role.provider)
        caps = provider.capabilities(role.model, role.capabilities)
        schema = strict_schema(out_model)
        sys_prompt = system
        if caps.structured_output != "json_schema":
            sys_prompt += ("\n\nRespond with ONLY one JSON object (no prose, no code fence) that matches "
                           f"this JSON schema:\n{json.dumps(schema)}")
        agent = agent_label or role_name
        meta = {**(meta or {}), "stage": stage, "agent": agent}
        usage = Usage()
        prompt = user
        last_error = ""
        for attempt in (1, 2):
            req = LLMRequest(system=sys_prompt, user=prompt, schema=schema, schema_name=out_model.__name__,
                             max_tokens=role.max_tokens, model=role.model, inference=dict(role.inference),
                             meta=meta)
            est_in = (len(sys_prompt) + len(prompt)) // 3 + 50
            reservation = self.budget.reserve(role.model, est_in, role.max_tokens, stage, agent)
            usage.reserved_usd += reservation.cost_usd
            try:
                async with self.sem:
                    resp = await provider.complete(req, caps)  # type: ignore[call-arg]
            except ProviderError as e:
                self.budget.release(reservation)
                self.record(stage, agent, {"attempt": attempt, "request": _req_dump(req), "error": str(e),
                                           "billed_unknown": e.billed_unknown})
                self.failures.append(f"{stage}/{agent}: provider error: {e}")
                return None, usage
            except BaseException:
                self.budget.release(reservation)
                raise
            cost = self.budget.settle(reservation, resp.tokens_in, resp.tokens_out, resp.latency_ms)
            usage.add(Usage(tokens_in=resp.tokens_in, tokens_out=resp.tokens_out, usage_reported_usd=cost,
                            latency_ms=resp.latency_ms, calls=1))
            parsed: Optional[T] = None
            try:
                data = extract_json(resp.text)
                if isinstance(data, dict) and data.get("__refusal__"):
                    raise ValueError("model refused the request (stop_reason=refusal)")
                parsed = out_model.model_validate(data)
            except (ValueError, ValidationError) as e:
                last_error = str(e)[:2000]
            self.record(stage, agent, {"attempt": attempt, "request": _req_dump(req), "response": resp.text,
                                       "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out,
                                       "usage_reported_usd": cost, "reserved_usd": reservation.cost_usd,
                                       "stop_reason": resp.stop_reason, "validation_error": last_error or None})
            if parsed is not None:
                return parsed, usage
            prompt = (f"{user}\n\n---\nYour previous reply could not be used. Validation error:\n{last_error}\n"
                      "Reply again with ONLY a valid JSON object matching the schema.")
        self.failures.append(f"{stage}/{agent}: invalid structured output after retry: {last_error[:200]}")
        return None, usage

    async def validate_model(self, role_name: str) -> None:
        """One minimal request (tiny max_tokens), counted in the budget. Raises ConfigError on failure."""
        role = self.cfg.role(role_name)
        provider = self._provider(role.provider)
        req = LLMRequest(system="Reply with {}.", user="ping", schema={}, schema_name="", max_tokens=16,
                         model=role.model, meta={"stage": "validate", "agent": role_name})
        reservation = self.budget.reserve(role.model, 20, 16, "validate", role_name)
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


def _req_dump(req: LLMRequest) -> dict[str, Any]:
    return {"model": req.model, "max_tokens": req.max_tokens, "inference": req.inference,
            "schema_name": req.schema_name, "system": req.system, "user": req.user}
