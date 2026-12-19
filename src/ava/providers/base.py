"""Provider protocol and capability flags."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol


@dataclass
class Capabilities:
    """What a provider/model accepts. Only supported parameters are ever sent."""

    supports_temperature: bool = False
    supports_effort: bool = False
    structured_output: Literal["json_schema", "json_object", "prompt"] = "prompt"


@dataclass
class LLMRequest:
    system: str
    user: str
    schema: dict[str, Any]
    schema_name: str
    max_tokens: int
    model: str
    inference: dict[str, Any] = field(default_factory=dict)
    # Machine-readable context: used ONLY by the mock provider to pick a fixture reply.
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Attempt:
    """One failed HTTP attempt that the provider retried (or gave up on)."""

    status: int              # HTTP status, 0 for a connection error
    reason: str              # e.g. "rate limited (HTTP 429)"
    wait_s: float = 0.0      # how long the provider waited before the next attempt
    billed_unknown: bool = False  # the request may have been processed (and billed) before it failed


@dataclass
class LLMResponse:
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: float
    model: str
    stop_reason: Optional[str] = None
    reasoning_tokens: int = 0  # part of tokens_out, when the API reports it
    raw_usage: dict[str, Any] = field(default_factory=dict)  # the provider's usage object, unchanged (audit trail)
    usage_note: str = ""  # set when tokens_out was corrected for output the provider did not report
    retried: list[Attempt] = field(default_factory=list)  # failed attempts before this successful one


class ProviderError(Exception):
    """The provider call failed (network, auth, bad request...)."""

    def __init__(self, message: str, billed_unknown: bool = False,
                 attempts: Optional[list[Attempt]] = None) -> None:
        super().__init__(message)
        self.billed_unknown = billed_unknown
        # every failed attempt, the last one included
        self.attempts: list[Attempt] = list(attempts or [])


class Provider(Protocol):
    name: str

    def capabilities(self, model: str, overrides: dict[str, Any]) -> Capabilities:
        ...

    async def complete(self, req: LLMRequest) -> LLMResponse:
        ...
