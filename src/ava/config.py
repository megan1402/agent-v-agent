"""Configuration: ava.toml + environment overrides + a tiny .env reader. Validates settings."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILTIN_PROVIDERS = {"anthropic", "mock"}


class ConfigError(Exception):
    """Configuration is invalid; the message names the bad setting."""


class Price(BaseModel):
    input_per_mtok: float
    output_per_mtok: float


class ProviderConfig(BaseModel):
    """An OpenAI-compatible endpoint, e.g. [providers.groq]. The key is read from ``key_env`` (env or .env)."""

    name: str
    kind: Literal["openai_compatible"] = "openai_compatible"
    base_url: str
    key_env: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    # retries for rate limits (HTTP 429), overload and server errors: bounded, waiting what the provider asks
    max_retries: int = 4
    max_retry_wait_s: float = 60.0  # longest single wait; a longer requested wait fails the call instead
    # The key belongs to a free-tier project (verify in the provider's console first): calls cost no money, so they
    # add $0 to the estimated bill (billed_usd). Model cost at list price (usage_reported_usd) is still recorded
    # and still counts against the run budget and equal shares, so results stay comparable with paid runs.
    free_tier: bool = False


class RoleConfig(BaseModel):
    """One LLM role: identity (name), role (prompt priorities), provider, model, inference settings."""

    name: str
    role: str
    provider: str = "anthropic"
    model: str = ""
    max_tokens: int = 8000
    enabled: bool = True
    inference: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)


EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


class StageLimits(BaseModel):
    """Per-stage limits for competitors, identical for every competitor. None = the agent's own setting."""

    max_tokens: Optional[int] = None   # output limit (reasoning tokens included, for reasoning models)
    effort: Optional[str] = None       # reasoning effort, sent only to providers that support it
    max_tests: Optional[int] = None    # attack / blackbox: how many tests to ask for (and keep)


class CompetitionConfig(BaseModel):
    """The iterative competition (``workflow = "compete"``). See PLAN.md section 3."""

    max_rounds: int = 3            # attack rounds; a revision phase sits between consecutive rounds
    patience: int = 2              # stop when the best verified score has not improved for this many rounds
    regression_policy: Literal["reject", "accept"] = "reject"  # a revision that breaks a test its parent passed
    agent_share: float = 0.7       # fraction of the run budget split equally among the competitors
    est_input_tokens: int = 6000   # input size assumed when checking that a round is affordable
    # each stage configurable on its own ([competition.attack] etc.)
    solve: StageLimits = Field(default_factory=StageLimits)
    blackbox: StageLimits = Field(default_factory=StageLimits)
    attack: StageLimits = Field(default_factory=lambda: StageLimits(max_tests=10))
    revise: StageLimits = Field(default_factory=StageLimits)

    def limits(self, stage: str) -> StageLimits:
        return getattr(self, stage) if stage in ("solve", "blackbox", "attack", "revise") else StageLimits()


class AppConfig(BaseModel):
    default_agents: list[str] = Field(default_factory=lambda: ["deepseek", "gemini"])
    concurrency: int = 4
    llm_batch_size: int = 12
    max_cost_usd: float = 2.0
    max_total_tokens: int = 1_500_000
    max_repair_iterations: int = 3
    timeout_ms: int = 2000
    mem_mb: int = 192
    recursion_limit: int = 3000
    agents: dict[str, RoleConfig] = Field(default_factory=dict)
    adjudicator: RoleConfig
    synthesizer: RoleConfig
    prices: dict[str, Price] = Field(default_factory=dict)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    runs_dir: Path = REPO_ROOT / "runs"
    competition: CompetitionConfig = Field(default_factory=CompetitionConfig)

    def role(self, name: str) -> RoleConfig:
        if name == "adjudicator":
            return self.adjudicator
        if name == "synthesizer":
            return self.synthesizer
        if name not in self.agents:
            raise ConfigError(f"unknown agent '{name}' (configured: {', '.join(self.agents)})")
        return self.agents[name]

    def price(self, model: str) -> Optional[Price]:
        return self.prices.get(model)


def run_roles(agents: list[str], synthesizer: bool = True) -> list[str]:
    """Every role a run may call: the configured competing agents (any number, any names), then the service roles
    (one adjudicator; one synthesizer, which a run may not need). The single place that lists them."""
    return [*agents, "adjudicator"] + (["synthesizer"] if synthesizer else [])


def read_dotenv(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE parser (comments, blank lines, optional quotes)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def secret(name: str) -> Optional[str]:
    """A key from the environment, else from the git-ignored .env."""
    return os.environ.get(name) or read_dotenv(REPO_ROOT / ".env").get(name) or None


def api_key() -> Optional[str]:
    """ANTHROPIC_API_KEY from the environment, else from the git-ignored .env."""
    return secret("ANTHROPIC_API_KEY")


def load_config(path: Optional[Path] = None, env: Optional[dict[str, str]] = None) -> AppConfig:
    """Load ava.toml and apply AVA_MODEL / AVA_MODEL_<ROLE> / AVA_RUNS_DIR overrides."""
    env = dict(os.environ if env is None else env)
    path = path or Path(env.get("AVA_CONFIG", REPO_ROOT / "ava.toml"))
    try:
        raw = tomllib.loads(Path(path).read_text())
    except FileNotFoundError as e:
        raise ConfigError(f"config file not found: {path}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from e
    run, budget, exe = raw.get("run", {}), raw.get("budget", {}), raw.get("execution", {})
    agents = {name: RoleConfig(name=name, **{"role": name, **cfg}) for name, cfg in raw.get("agents", {}).items()}
    data: dict[str, Any] = {
        **{k: run[k] for k in ("default_agents", "concurrency", "llm_batch_size") if k in run},
        **{k: budget[k] for k in ("max_cost_usd", "max_total_tokens", "max_repair_iterations") if k in budget},
        **{k: exe[k] for k in ("timeout_ms", "mem_mb", "recursion_limit") if k in exe},
        "agents": agents,
        "adjudicator": RoleConfig(name="adjudicator", role="adjudicator", **raw.get("adjudicator", {})),
        "synthesizer": RoleConfig(name="synthesizer", role="synthesizer", **raw.get("synthesizer", {})),
        "prices": {m: Price(**p) for m, p in raw.get("prices", {}).items()},
        "providers": {n: ProviderConfig(name=n, **p) for n, p in raw.get("providers", {}).items()},
        "competition": CompetitionConfig(**raw.get("competition", {})),
    }
    if env.get("AVA_RUNS_DIR"):
        data["runs_dir"] = Path(env["AVA_RUNS_DIR"])
    cfg = AppConfig(**data)
    for role in [*cfg.agents.values(), cfg.adjudicator, cfg.synthesizer]:
        if env.get("AVA_MODEL"):
            role.model = env["AVA_MODEL"]
        override = env.get(f"AVA_MODEL_{role.name.upper()}")
        if override:
            role.model = override
    validate_static(cfg)
    return cfg


def validate_static(cfg: AppConfig) -> None:
    """Checks that need no network: numbers in range, providers known."""
    if cfg.max_cost_usd <= 0:
        raise ConfigError("budget.max_cost_usd must be > 0")
    if cfg.max_total_tokens <= 0:
        raise ConfigError("budget.max_total_tokens must be > 0")
    if not 0 <= cfg.max_repair_iterations <= 10:
        raise ConfigError("budget.max_repair_iterations must be between 0 and 10")
    if cfg.concurrency < 1:
        raise ConfigError("run.concurrency must be >= 1")
    comp = cfg.competition
    if not 1 <= comp.max_rounds <= 10:
        raise ConfigError("competition.max_rounds must be between 1 and 10")
    if not 1 <= comp.patience <= 10:
        raise ConfigError("competition.patience must be between 1 and 10")
    if not 0.1 <= comp.agent_share <= 0.95:
        raise ConfigError("competition.agent_share must be between 0.1 and 0.95")
    for stage in ("solve", "blackbox", "attack", "revise"):
        lim = comp.limits(stage)
        if lim.max_tokens is not None and lim.max_tokens < 16:
            raise ConfigError(f"competition.{stage}.max_tokens must be >= 16")
        if lim.effort is not None and lim.effort not in EFFORTS:
            raise ConfigError(f"competition.{stage}.effort must be one of {', '.join(EFFORTS)}")
        if lim.max_tests is not None and not 1 <= lim.max_tests <= 20:
            raise ConfigError(f"competition.{stage}.max_tests must be between 1 and 20")
    for name, prov in cfg.providers.items():
        if name in BUILTIN_PROVIDERS:
            raise ConfigError(f"[providers.{name}] '{name}' is a built-in provider name; choose another")
        if not prov.base_url.startswith("https://"):
            raise ConfigError(f"[providers.{name}] base_url must start with https://")
        if not prov.key_env:
            raise ConfigError(f"[providers.{name}] key_env must name the environment variable holding the key")
        if not 0 <= prov.max_retries <= 10:
            raise ConfigError(f"[providers.{name}] max_retries must be between 0 and 10")
        if not 0 < prov.max_retry_wait_s <= 300:
            raise ConfigError(f"[providers.{name}] max_retry_wait_s must be between 0 and 300")
    known = BUILTIN_PROVIDERS | set(cfg.providers)
    for role in [*cfg.agents.values(), cfg.adjudicator, cfg.synthesizer]:
        if role.provider not in known:
            raise ConfigError(f"[{role.name}] provider '{role.provider}' is unknown "
                              f"(known: {', '.join(sorted(known))})")
        if role.max_tokens < 16:
            raise ConfigError(f"[{role.name}] max_tokens must be >= 16")


DEMO_PLAYERS = ("builder", "skeptic", "optimizer")


def apply_mock(cfg: AppConfig) -> AppConfig:
    """--mock: every role uses the deterministic mock provider, and the competitors are the demo players.

    Their answers are scripted (with deliberate bugs), so they never carry the name of a real model."""
    cfg.agents = {n: RoleConfig(name=n, role=n, max_tokens=12000) for n in DEMO_PLAYERS}
    cfg.default_agents = list(DEMO_PLAYERS[:2])
    for role in [*cfg.agents.values(), cfg.adjudicator, cfg.synthesizer]:
        role.provider, role.model = "mock", "mock"
    return cfg


def validate_for_real_run(cfg: AppConfig, roles: list[str]) -> None:
    """Before any real request: provider known, model set, price present, key present."""
    for name in roles:
        role = cfg.role(name)
        if role.provider == "mock":
            continue
        if not role.model:
            raise ConfigError(f"[{name}] model is not set (ava.toml or AVA_MODEL_{name.upper()})")
        if cfg.price(role.model) is None:
            raise ConfigError(f"[{name}] model '{role.model}' has no entry in [prices]; real calls refused")
        if role.provider == "anthropic" and not api_key():
            raise ConfigError("ANTHROPIC_API_KEY is not set (environment or .env)")
        prov = cfg.providers.get(role.provider)
        if prov is not None and not secret(prov.key_env):
            raise ConfigError(f"[{name}] {prov.key_env} is not set (environment or .env) for provider "
                              f"'{role.provider}'")
