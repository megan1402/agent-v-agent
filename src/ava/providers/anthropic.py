"""Anthropic Messages API provider (official ``anthropic`` SDK)."""

from __future__ import annotations

import json
import time
from typing import Any

from ava.providers.base import Capabilities, LLMRequest, LLMResponse, ProviderError


class AnthropicProvider:
    """Structured output via ``output_config.format`` (json_schema) when supported."""

    name = "anthropic"

    def __init__(self, api_key: str, timeout_s: float = 600.0) -> None:
        import anthropic

        self._sdk = anthropic
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s, max_retries=2)

    def capabilities(self, model: str, overrides: dict[str, Any]) -> Capabilities:
        # Current Claude models reject sampling parameters and accept effort + json_schema output.
        caps = Capabilities(supports_temperature=False, supports_effort=True, structured_output="json_schema")
        for key, value in overrides.items():
            if hasattr(caps, key):
                setattr(caps, key, value)
        return caps

    def build_params(self, req: LLMRequest, caps: Capabilities) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": req.model, "max_tokens": req.max_tokens, "system": req.system,
            "messages": [{"role": "user", "content": req.user}],
        }
        output_config: dict[str, Any] = {}
        if caps.structured_output == "json_schema" and req.schema:
            output_config["format"] = {"type": "json_schema", "schema": req.schema}
        if caps.supports_effort and req.inference.get("effort"):
            output_config["effort"] = req.inference["effort"]
        if output_config:
            params["output_config"] = output_config
        extra: dict[str, Any] = {}
        if caps.supports_temperature and "temperature" in req.inference:
            extra["temperature"] = req.inference["temperature"]
        if extra:
            params["extra_body"] = extra
        return params

    async def complete(self, req: LLMRequest, caps: Capabilities | None = None) -> LLMResponse:
        caps = caps or self.capabilities(req.model, {})
        params = self.build_params(req, caps)
        start = time.monotonic()
        sdk = self._sdk
        try:
            if req.max_tokens > 16000:
                async with self.client.messages.stream(**params) as stream:
                    msg = await stream.get_final_message()
            else:
                msg = await self.client.messages.create(**params)
        except sdk.AuthenticationError as e:
            raise ProviderError(f"authentication failed: check ANTHROPIC_API_KEY ({e})") from e
        except sdk.NotFoundError as e:
            raise ProviderError(f"model '{req.model}' not found or not available: {e}") from e
        except sdk.BadRequestError as e:
            raise ProviderError(f"bad request for model '{req.model}': {e}") from e
        except sdk.RateLimitError as e:
            raise ProviderError(f"rate limited: {e}", billed_unknown=True) from e
        except sdk.APIStatusError as e:
            raise ProviderError(f"API error {e.status_code}: {e}", billed_unknown=True) from e
        except sdk.APIConnectionError as e:
            raise ProviderError(f"connection error: {e}", billed_unknown=True) from e
        latency = (time.monotonic() - start) * 1000
        if msg.stop_reason == "refusal":
            text = json.dumps({"__refusal__": True})
        else:
            text = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")
        usage = msg.usage
        tokens_in = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) \
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
        return LLMResponse(text=text, tokens_in=tokens_in, tokens_out=usage.output_tokens or 0,
                           latency_ms=latency, model=req.model, stop_reason=msg.stop_reason)
