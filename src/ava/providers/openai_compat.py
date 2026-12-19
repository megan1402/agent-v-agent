"""Provider for any OpenAI-compatible Chat Completions API (Groq, DeepSeek, Gemini's compatibility endpoint).

Uses only the standard library (urllib in a worker thread): no extra dependency. The API key is read by the
caller from the environment or .env and is sent only to the configured https base URL.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from ava.providers.base import Attempt, Capabilities, LLMRequest, LLMResponse, ProviderError

RETRY_STATUS = {429, 500, 502, 503, 504}
# Rejected before any processing (not billed): rate limits and "overloaded". Other 5xx may have been processed.
NOT_BILLED_STATUS = {429, 503}
_WAIT_HINT = re.compile(r"(?:try again|retry) in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", re.I)
_WAIT_HINT_MS = re.compile(r"(?:try again|retry) in ([\d.]+)ms", re.I)
# urllib's default "Python-urllib/x.y" is blocked by some providers' firewalls (Groq: Cloudflare error 1010).
USER_AGENT = "ava-agent-v-agent/0.1"
STOP_REASONS = {"length": "max_tokens", "stop": "end_turn", "content_filter": "refusal"}

# (url, headers, body bytes, timeout) -> (status, response body bytes[, response headers]). Replaced in tests.
Transport = Callable[[str, dict[str, str], bytes, float], tuple[Any, ...]]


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


def urllib_transport(url: str, headers: dict[str, str], body: bytes,
                     timeout: float) -> tuple[int, bytes, dict[str, str]]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout,  # noqa: S310 (https enforced by config)
                                    context=tls_context()) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b"", {k.lower(): v for k, v in (e.headers or {}).items()}


def wait_hint_s(headers: dict[str, str], body: bytes) -> Optional[float]:
    """How long the provider asked us to wait: the Retry-After header (seconds), else a message such as
    Groq's "Please try again in 16.0575s" / "in 1m2.5s" / "in 350ms". None when there is no hint."""
    ra = headers.get("retry-after", "").strip()
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            pass
    text = body[:2000].decode(errors="replace")
    m = _WAIT_HINT_MS.search(text)
    if m:
        return float(m.group(1)) / 1000
    m = _WAIT_HINT.search(text)
    if m and any(m.groups()):
        h, mi, sec = (float(g) if g else 0.0 for g in m.groups())
        return h * 3600 + mi * 60 + sec
    return None


class OpenAICompatProvider:
    """One configured endpoint, e.g. ``[providers.groq]`` in ava.toml.

    structured_output modes: ``json_schema`` (response_format with the strict schema), ``json_object``
    (response_format json_object + schema in the prompt) or ``prompt`` (schema in the prompt only).
    """

    def __init__(self, name: str, base_url: str, api_key: str, defaults: Optional[dict[str, Any]] = None,
                 timeout_s: float = 600.0, max_retries: int = 4, transport: Transport = urllib_transport,
                 retry_wait_s: float = 2.0, max_retry_wait_s: float = 60.0,
                 sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        if not base_url.startswith("https://"):
            raise ValueError(f"provider '{name}': base_url must use https:// (got {base_url!r})")
        self.name = name
        self.url = base_url.rstrip("/") + "/chat/completions"
        self._key = api_key
        self.defaults = dict(defaults or {})
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.transport = transport
        self.retry_wait_s = retry_wait_s          # first backoff step when the provider gives no hint
        self.max_retry_wait_s = max_retry_wait_s  # longest single wait; a longer requested wait ends the call
        self._sleep = sleep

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
        attempts: list[Attempt] = []
        status, raw = 0, b""
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                got = await asyncio.to_thread(self.transport, self.url, headers, payload, self.timeout_s)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                failed = Attempt(0, f"connection error: {e}", billed_unknown=True)
                attempts.append(failed)
                if last:
                    raise ProviderError(f"{self.name}: connection error after {len(attempts)} attempt(s): {e}",
                                        billed_unknown=True, attempts=attempts) from e
                failed.wait_s = self._backoff(attempt, None)
                await self._sleep(failed.wait_s)
                continue
            status, raw = got[0], got[1]
            resp_headers: dict[str, str] = got[2] if len(got) > 2 else {}
            if status in RETRY_STATUS:
                failed = Attempt(status, _short_reason(status), billed_unknown=status not in NOT_BILLED_STATUS)
                attempts.append(failed)
                hint = wait_hint_s(resp_headers, raw)
                if hint is not None and hint > self.max_retry_wait_s:
                    raise _status_error(self.name, req.model, status, raw, attempts,
                                        note=f"the provider asked to wait {hint:.0f}s, more than the "
                                             f"{self.max_retry_wait_s:.0f}s limit")
                if last:
                    raise _status_error(self.name, req.model, status, raw, attempts,
                                        note=f"gave up after {len(attempts)} attempt(s)")
                failed.wait_s = self._backoff(attempt, hint)
                await self._sleep(failed.wait_s)
                continue
            break
        latency = (time.monotonic() - start) * 1000
        if status != 200:
            raise _status_error(self.name, req.model, status, raw, attempts)
        try:
            data = json.loads(raw)
            choice = data["choices"][0]
            text = (choice.get("message") or {}).get("content") or ""
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as e:
            attempts.append(Attempt(status, "unreadable response", billed_unknown=True))
            raise ProviderError(f"{self.name}: unexpected response shape: {raw[:300]!r}", billed_unknown=True,
                                attempts=attempts) from e
        if not usage:  # never under-count: charge the worst case the request allowed
            usage = {"prompt_tokens": (len(req.system) + len(req.user)) // 3, "completion_tokens": req.max_tokens}
        stop = STOP_REASONS.get(choice.get("finish_reason") or "", choice.get("finish_reason"))
        if stop == "refusal":
            text = json.dumps({"__refusal__": True})
        tokens_in, tokens_out, reasoning, note = billable_usage(usage, stop, req.max_tokens)
        return LLMResponse(text=text.strip(), tokens_in=tokens_in, tokens_out=tokens_out, latency_ms=latency,
                           model=req.model, stop_reason=stop, reasoning_tokens=reasoning, retried=attempts,
                           raw_usage=dict(data.get("usage") or {}), usage_note=note)

    def _backoff(self, attempt: int, hint: Optional[float]) -> float:
        """The provider's own wait hint (+0.5s margin) when given, else exponential: 2, 4, 8, 16... seconds.
        Never more than max_retry_wait_s."""
        wait = hint + 0.5 if hint is not None else self.retry_wait_s * (2 ** attempt)
        return min(wait, self.max_retry_wait_s)


def billable_usage(usage: dict[str, Any], stop: Optional[str], max_tokens: int) -> tuple[int, int, int, str]:
    """(tokens_in, tokens_out, reasoning_tokens, note) to charge for one reply, never fewer than were generated.

    Providers differ in where reasoning ("thinking") tokens appear. DeepSeek includes them in completion_tokens and
    reports completion_tokens_details.reasoning_tokens. Gemini's OpenAI-compatible endpoint does not document it, and
    a real Gemini reply was cut off at max_tokens=12000 while reporting only 477 completion tokens. So:
    * tokens counted in total_tokens but in neither prompt_tokens nor completion_tokens are hidden output (billed
      as output, like Gemini's thinking tokens) and are added to tokens_out;
    * a reply stopped by the output limit is charged the whole limit when it reports less (the limit was spent).
    """
    tokens_in = int(usage.get("prompt_tokens") or 0)
    tokens_out = int(usage.get("completion_tokens") or 0)
    reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    notes = []
    hidden = total - tokens_in - tokens_out if total else 0
    if hidden > 0:
        tokens_out += hidden
        reasoning += hidden
        notes.append(f"{hidden} tokens in total_tokens but not in completion_tokens counted as output")
    if stop == "max_tokens" and tokens_out < max_tokens:
        missing = max_tokens - tokens_out
        tokens_out, reasoning = max_tokens, reasoning + missing
        notes.append(f"stopped at max_tokens but reported {max_tokens - missing}: charged the full limit")
    return tokens_in, tokens_out, reasoning, "; ".join(notes)


def _short_reason(status: int) -> str:
    if status == 429:
        return "rate limited (HTTP 429)"
    if status == 503:
        return "provider overloaded (HTTP 503)"
    return f"server error (HTTP {status})"


def _status_error(name: str, model: str, status: int, raw: bytes, attempts: Optional[list[Attempt]] = None,
                  note: str = "") -> ProviderError:
    err = _status_error_base(name, model, status, raw)
    if note:
        err = ProviderError(f"{err} [{note}]", err.billed_unknown)
    err.attempts = list(attempts or [])
    return err


def _status_error_base(name: str, model: str, status: int, raw: bytes) -> ProviderError:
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
    if status == 429:  # rejected before processing: not billed
        return ProviderError(f"{name}: rate limited (HTTP 429): {detail}", billed_unknown=False)
    if status == 503:
        return ProviderError(f"{name}: provider overloaded (HTTP 503): {detail}", billed_unknown=False)
    return ProviderError(f"{name}: API error (HTTP {status}): {detail}", billed_unknown=True)
