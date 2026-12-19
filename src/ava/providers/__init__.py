"""Model providers and the factory that builds the ones a run needs."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ava.config import AppConfig, ConfigError, api_key, secret


def build_providers(cfg: AppConfig, roles: list[str], mock_dir: Optional[Path] = None,
                    mock_latency_s: float = 0.0) -> dict[str, Any]:
    """Instantiate each provider used by ``roles`` (mock, anthropic, or a configured [providers.<name>])."""
    providers: dict[str, Any] = {}
    for name in {cfg.role(r).provider for r in roles}:
        if name == "mock":
            from ava.providers.mock import MockProvider

            providers[name] = MockProvider(mock_dir or Path("."), latency_s=mock_latency_s)
        elif name == "anthropic":
            from ava.providers.anthropic import AnthropicProvider

            providers[name] = AnthropicProvider(api_key() or "")
        elif name in cfg.providers:
            from ava.providers.openai_compat import OpenAICompatProvider

            prov = cfg.providers[name]
            providers[name] = OpenAICompatProvider(name, prov.base_url, secret(prov.key_env) or "",
                                                   defaults=prov.capabilities, max_retries=prov.max_retries,
                                                   max_retry_wait_s=prov.max_retry_wait_s)
        else:
            raise ConfigError(f"provider '{name}' is not configured")
    return providers
