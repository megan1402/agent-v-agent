"""Benchmark configurations (section 12). A B label never gets extra attempts."""

from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class BenchConfig:
    name: str
    workflow: str
    n_agents: int  # the first n of the configuration's default_agents compete
    budget_controlled: bool
    description: str
    agents: tuple[str, ...] = ()  # filled in by with_agents

    def with_agents(self, default_agents: list[str]) -> BenchConfig:
        if len(default_agents) < self.n_agents:
            raise ValueError(f"{self.name} needs {self.n_agents} models in default_agents (ava.toml)")
        return replace(self, agents=tuple(default_agents[:self.n_agents]))


CONFIGS: dict[str, BenchConfig] = {c.name: c for c in [
    BenchConfig("B1", "single", 1, False, "single agent, exactly one attempt"),
    BenchConfig("B2", "self_repair", 1, False, "single agent + self-generated tests + self-repair"),
    BenchConfig("B3", "multi_select", 2, False,
                "multiple independent agents + candidate selection (no attacking)"),
    BenchConfig("B4", "adversarial", 2, False, "full adversarial pipeline"),
    BenchConfig("C1", "sample", 1, True, "single agent, repeated independent sampling + selection"),
    BenchConfig("C2", "self_repair_budget", 1, True, "single agent, iterative self-testing and repair"),
    BenchConfig("C3", "multi_sample", 2, True, "multiple independent agents + selection"),
    BenchConfig("C4", "adversarial", 2, True, "full adversarial pipeline (sets the budget)"),
]}
TOKEN_TOLERANCE = 0.15  # C1-C3 must land within +-15% of C4's measured average


def parse(spec: str) -> list[BenchConfig]:
    """'B1', 'B1,C2', 'B' (all B), 'C' (all C) or 'all'. C1-C3 always bring C4 (it sets their budget),
    and C4 runs first."""
    out: list[str] = []
    for part in (p.strip().upper() for p in spec.split(",") if p.strip()):
        if part == "ALL":
            out += list(CONFIGS)
        elif part in ("B", "C"):
            out += [n for n in CONFIGS if n.startswith(part)]
        elif part in CONFIGS:
            out.append(part)
        else:
            raise ValueError(f"unknown benchmark configuration '{part}' (B1-B4, C1-C4, B, C or all)")
    names = list(dict.fromkeys(out))
    if any(n in ("C1", "C2", "C3") for n in names) and "C4" not in names:
        names.append("C4")
    names.sort(key=lambda n: (n != "C4", n))
    return [CONFIGS[n] for n in names]
