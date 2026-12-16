"""Provider for any OpenAI-compatible Chat Completions API (Groq, DeepSeek, Gemini's compatibility endpoint).

Uses only the standard library (urllib in a worker thread): no extra dependency. The API key is read by the
caller from the environment or .env and is sent only to the configured https base URL.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from ava.providers.base import Capabilities, LLMRequest, LLMResponse, ProviderError

RETRY_STATUS = {429, 500, 502, 503, 504}
# urllib's default "Python-urllib/x.y" is blocked by some providers' firewalls (Groq: Cloudflare error 1010).
USER_AGENT = "ava-agent-v-agent/0.1"
STOP_REASONS = {"length": "max_tokens", "stop": "end_turn", "content_filter": "refusal"}

# (url, headers, body bytes, timeout) -> (status, response body bytes). Replaced in tests.
Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


SYSTEM_CA_FILES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt")
_ssl_context: Optional[ssl.SSLContext] = None


def tls_context() -> ssl.SSLContext:
    """Verifying TLS context. python.org's macOS Python ships without CA certificates, so fall back to the
    OS trust store (truststore, if installed) or the system CA bundle. Verification is never disabled."""
    global _ssl_context
    if _ssl_context is None:
        try:
            import truststore

            _ssl_context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except ImportError:
            ctx = ssl.create_default_context()
            if not ctx.get_ca_certs():
                for path in SYSTEM_CA_FILES:
                    if os.path.isfile(path):
                        ctx.load_verify_locations(cafile=path)
                        break
            _ssl_context = ctx
    return _ssl_context


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout,  # noqa: S310 (https enforced by config)
                                    context=tls_context()) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


class OpenAICompatProvider:
    """One configured endpoint, e.g. ``[providers.groq]`` in ava.toml.

    structured_output modes: ``json_schema`` (response_format with the strict schema), ``json_object``
    (response_format json_object + schema in the prompt) or ``prompt`` (schema in the prompt only).
    """

    def __init__(self, name: str, base_url: str, api_key: str, defaults: Optional[dict[str, Any]] = None,
                 timeout_s: float = 600.0, max_retries: int = 2, transport: Transport = urllib_transport,
                 retry_wait_s: float = 1.0) -> None:
        if not base_url.startswith("https://"):
            raise ValueError(f"provider '{name}': base_url must use https:// (got {base_url!r})")
        self.name = name
        self.url = base_url.rstrip("/") + "/chat/completions"
        self._key = api_key
        self.defaults = dict(defaults or {})
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.transport = transport
        self.retry_wait_s = retry_wait_s

    def capabilities(self, model: str, overrides: dict[str, Any]) -> Capabilities:
        caps = Capabilities(supports_temperature=False, supports_effort=False, structured_output="json_object")
        for key, value in {**self.defaults, **overrides}.items():
            if hasattr(caps, key):
                setattr(caps, key, value)
        return caps

    def build_body(self, req: LLMRequest, caps: Capabilities) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": req.model, "max_tokens": req.max_tokens,
            "messages": [{"role": "system", "content": req.system}, {"role": "user", "content": req.user}],
        }
        if req.schema and caps.structured_output == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": req.schema_name or "output", "schema": req.schema, "strict": True}}
        elif req.schema and caps.structured_output == "json_object":
            body["response_format"] = {"type": "json_object"}
        if caps.supports_effort and req.inference.get("effort"):
            body["reasoning_effort"] = req.inference["effort"]
        if caps.supports_temperature and "temperature" in req.inference:
            body["temperature"] = req.inference["temperature"]
        return body

    async def complete(self, req: LLMRequest, caps: Capabilities | None = None) -> LLMResponse:
        caps = caps or self.capabilities(req.model, {})
        payload = json.dumps(self.build_body(req, caps)).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._key}",
                   "User-Agent": USER_AGENT, "Accept": "application/json"}
        start = time.monotonic()
        status, raw = 0, b""
        for attempt in range(self.max_retries + 1):
            try:
                status, raw = await asyncio.to_thread(self.transport, self.url, headers, payload, self.timeout_s)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt == self.max_retries:
                    raise ProviderError(f"{self.name}: connection error: {e}", billed_unknown=True) from e
                await asyncio.sleep(self.retry_wait_s * (attempt + 1))
                continue
            if status in RETRY_STATUS and attempt < self.max_retries:
                await asyncio.sleep(self.retry_wait_s * (attempt + 1))
                continue
            break
        latency = (time.monotonic() - start) * 1000
        if status != 200:
            raise _status_error(self.name, req.model, status, raw)
        try:
            data = json.loads(raw)
            choice = data["choices"][0]
            text = (choice.get("message") or {}).get("content") or ""
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ProviderError(f"{self.name}: unexpected response shape: {raw[:300]!r}", billed_unknown=True) from e
        if not usage:  # never under-count: charge the worst case the request allowed
            usage = {"prompt_tokens": (len(req.system) + len(req.user)) // 3, "completion_tokens": req.max_tokens}
        stop = STOP_REASONS.get(choice.get("finish_reason") or "", choice.get("finish_reason"))
        if stop == "refusal":
            text = json.dumps({"__refusal__": True})
        return LLMResponse(text=text.strip(), tokens_in=int(usage.get("prompt_tokens") or 0),
                           tokens_out=int(usage.get("completion_tokens") or 0), latency_ms=latency,
                           model=req.model, stop_reason=stop)


def _status_error(name: str, model: str, status: int, raw: bytes) -> ProviderError:
    detail = raw[:500].decode(errors="replace")
    if status == 403 and "error code: 1010" in detail:
        return ProviderError(f"{name}: blocked by the provider's firewall (HTTP 403, Cloudflare 1010), "
                             "not a key problem")
    if status in (401, 403):
        return ProviderError(f"{name}: authentication failed (HTTP {status}): check the API key ({detail})")
    if status == 404:
        return ProviderError(f"{name}: model '{model}' not found or endpoint wrong (HTTP 404): {detail}")
    if status in (400, 422):
        return ProviderError(f"{name}: bad request for model '{model}' (HTTP {status}): {detail}")
    if status == 429:
        return ProviderError(f"{name}: rate limited (HTTP 429): {detail}", billed_unknown=True)
    return ProviderError(f"{name}: API error (HTTP {status}): {detail}", billed_unknown=True)
