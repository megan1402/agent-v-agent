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
class LLMResponse:
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: float
    model: str
    stop_reason: Optional[str] = None


class ProviderError(Exception):
    """The provider call failed (network, auth, bad request...)."""

    def __init__(self, message: str, billed_unknown: bool = False) -> None:
        super().__init__(message)
        self.billed_unknown = billed_unknown


class Provider(Protocol):
    name: str

    def capabilities(self, model: str, overrides: dict[str, Any]) -> Capabilities:
        ...

    async def complete(self, req: LLMRequest) -> LLMResponse:
        ...
