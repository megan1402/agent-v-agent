"""Per-run benchmark metrics and bootstrap confidence intervals. Pure functions."""

from __future__ import annotations

import random
from statistics import mean
from typing import Any, Optional, Sequence

from ava import evaluation as E
from ava.models import ExecStatus, Phase, RunState, TestStatus


def generated(state: RunState) -> list[Any]:
    return [t for t in state.tests if t.phase != Phase.USER and not t.is_probe]


def run_metrics(state: RunState, latency_s: float) -> dict[str, Any]:
    """Metrics readable from the run folder alone (no held-out data)."""
    gen = generated(state)
    suite_ids = set(state.suite.test_ids) if state.suite else set()
    clusters = {E.cluster_key(r) for r in state.results
                if r.status not in (ExecStatus.PASSED, ExecStatus.INFRA_ERROR) and r.test_id in suite_ids}
    verified = len(state.rejected_regressions) + sum(1 for c in state.candidates if c.origin in ("synth", "verify_repair")
                                                       and c.id not in {r.candidate_id for r in state.rejected_regressions})
    ever_ambiguous = [t for t in gen if t.status in (TestStatus.AMBIGUOUS, TestStatus.UNRESOLVED)
                      or any(a.verdict == "ambiguous" for a in t.adjudication_history)]
    b = state.budget
    return {
        "final_state": state.current_state.value,
        "candidates": len(state.candidates),
        "failure_clusters": len(clusters),
        "regression_rate": (len(state.rejected_regressions) / verified) if verified else None,
        "rejected_generated_rate": (sum(t.status == TestStatus.REJECTED for t in gen) / len(gen)) if gen else None,
        "ambiguity_rate": (len(ever_ambiguous) / len(gen)) if gen else None,
        "tokens": b.tokens_in + b.tokens_out,
        "estimated_usd": b.total_reserved_usd,
        "usage_usd": b.usage_reported_usd,
        "latency_s": latency_s,
    }


def precision_recall(labels: Sequence[tuple[bool, bool]]) -> tuple[Optional[float], Optional[float]]:
    """labels: (truly_valid, accepted). Positive class = accepted / valid."""
    tp = sum(1 for v, a in labels if v and a)
    fp = sum(1 for v, a in labels if not v and a)
    fn = sum(1 for v, a in labels if v and not a)
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    return prec, rec


def bootstrap_ci(values: Sequence[float], n: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    """Mean and percentile bootstrap 95% CI. Deterministic (seeded)."""
    vals = [float(v) for v in values]
    if not vals:
        return float("nan"), float("nan"), float("nan")
    rng = random.Random(seed)
    means = sorted(mean(rng.choice(vals) for _ in vals) for _ in range(n))
    return mean(vals), means[int(0.025 * n)], means[int(0.975 * n) - 1]
