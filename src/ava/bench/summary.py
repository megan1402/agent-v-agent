"""summary.md, computed from the SQLite index only."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any, Optional

from ava.bench.configs import CONFIGS, TOKEN_TOLERANCE
from ava.bench.metrics import bootstrap_ci, precision_recall

FULL_RUN = "./ava bench all --tasks 30 --repeats 3 --confirm-spend"

METRICS = [  # (column, label, format)
    ("heldout_pass_all", "held-out pass@1 (all hidden tests pass)", "{:.2f}"),
    ("heldout_pass_rate", "held-out pass rate", "{:.3f}"),
    ("failure_clusters", "failure clusters found", "{:.2f}"),
    ("regression_rate", "regression rate (VERIFY rejections / verified)", "{:.2f}"),
    ("rejected_generated_rate", "generated tests rejected by ava", "{:.2f}"),
    ("invalid_generated_rate", "generated tests truly invalid (reference-labelled)", "{:.2f}"),
    ("ambiguity_rate", "ambiguity rate", "{:.2f}"),
    ("tokens", "tokens", "{:.0f}"),
    ("estimated_usd", "estimated/reserved cost (USD)", "{:.4f}"),
    ("usage_usd", "usage-reported cost (USD)", "{:.4f}"),
    ("latency_s", "latency (s)", "{:.1f}"),
]


def _fmt(vals: list[Any], fmt: str) -> str:
    vals = [v for v in vals if v is not None]
    if not vals:
        return "n/a"
    m, lo, hi = bootstrap_ci(vals)
    if any(math.isnan(x) for x in (m, lo, hi)):
        return "n/a"
    return f"{fmt.format(m)} [{fmt.format(lo)}, {fmt.format(hi)}]"


def write(bench_dir: Path, db: Path, meta: dict[str, Any]) -> Path:
    con = sqlite3.connect(db)
    configs = [r[0] for r in con.execute("SELECT DISTINCT config FROM runs ORDER BY config")]
    lines = [f"# Benchmark summary ({meta['timestamp']})", "",
             f"- **Mode:** {'MOCK providers: measures the plumbing, NOT model quality' if meta['mock'] else 'real API'}",
             f"- **Dataset:** {meta['dataset']} (EvalPlus HumanEval+ Mini v0.1.10, Apache-2.0)",
             f"- **Tasks ({len(meta['tasks'])}):** {', '.join(meta['tasks'])}",
             f"- **Repeats:** {meta['repeats']} per configuration; runner: {meta['runner']}",
             f"- **Spent (usage-reported):** ${meta.get('spent_usd', 0):.4f}"
             + (f" of a hard limit of ${meta['max_total_usd']:.2f}" if meta.get("max_total_usd") else ""),
             *([f"- **Stopped early:** {meta['skipped_runs']} run(s) not started because the total limit was "
                "reached; configurations may cover different tasks, so compare with care."]
               if meta.get("skipped_runs") else []),
             "- **Models:** " + (", ".join(f"{r} = {m}" for r, m in meta.get("models", {}).items()) or "n/a"),
             "- Values: mean over runs with a bootstrap 95% CI (2000 resamples) in brackets.", ""]
    header = "| metric | " + " | ".join(f"{c} ({CONFIGS[c].description})" for c in configs) + " |"
    lines += [header, "|---|" + "---|" * len(configs)]
    cols: dict[str, dict[str, list[Any]]] = {}
    for c in configs:
        rows = con.execute(f"SELECT {', '.join(m for m, _, _ in METRICS)} FROM runs WHERE config=?", (c,)).fetchall()
        cols[c] = {m: [r[i] for r in rows] for i, (m, _, _) in enumerate(METRICS)}
    lines.append("| runs | " + " | ".join(str(len(cols[c]["tokens"])) for c in configs) + " |")
    for m, label, fmt in METRICS:
        lines.append(f"| {label} | " + " | ".join(_fmt(cols[c][m], fmt) for c in configs) + " |")
    pr = []
    for c in configs:
        labels = con.execute("SELECT l.truly_valid, l.accepted FROM labels l JOIN runs r ON l.run_dir=r.run_dir "
                             "WHERE r.config=?", (c,)).fetchall()
        p, r = precision_recall([(bool(v), bool(a)) for v, a in labels])
        pr.append(f"P={_opt(p)} R={_opt(r)} (n={len(labels)})")
    lines.append("| adjudication precision / recall (accept = valid) | " + " | ".join(pr) + " |")
    lines += ["", "## Budget control (C1-C3 vs C4)", ""]
    c4 = _mean(con, "C4")
    if c4 is None:
        lines.append("No C configurations in this benchmark.")
    else:
        lines.append(f"C4 measured average: {c4:.0f} tokens per run (the target for C1-C3).")
        for c in ("C1", "C2", "C3"):
            m = _mean(con, c)
            if m is not None:
                ratio = m / c4 if c4 else float("nan")
                ok = abs(ratio - 1) <= TOKEN_TOLERANCE
                lines.append(f"- {c}: {m:.0f} tokens ({ratio:.2f}x) — "
                             + ("within +-15%" if ok else "**OUTSIDE +-15%**: not budget-comparable"))
    lines += ["", "## Per-run final states", ""]
    for c in configs:
        states = con.execute("SELECT final_state, COUNT(*) FROM runs WHERE config=? GROUP BY final_state",
                             (c,)).fetchall()
        lines.append(f"- {c}: " + ", ".join(f"{s}: {n}" for s, n in states))
    lines += ["", "## Limitations", "",
              "- **Public-benchmark contamination:** HumanEval is public; models may have seen the tasks.",
              "- **LLM adjudication error:** see the precision/recall row; reference labels exist only for "
              "exact/raises tests.",
              "- **Finite test coverage:** the hidden tests are the EvalPlus *Mini* subset; passing them is "
              "evidence, not proof of correctness. Floats compared with tolerance 1e-6.",
              "- Generated inputs that coincide with hidden inputs are not treated as leakage.",
              "- B1 has exactly one attempt; B labels never get extra attempts.",
              "", "## Reproduce", "", f"Full run (real money; check `ava.toml` prices and budget first): `{FULL_RUN}`",
              f"Index: `{db.name}` (rebuild from the run folders with `ava.bench.index.build`)."]
    out = bench_dir / "summary.md"
    out.write_text("\n".join(lines) + "\n")
    con.close()
    return out


def _opt(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:.2f}"


def _mean(con: sqlite3.Connection, config: str) -> Optional[float]:
    row = con.execute("SELECT AVG(tokens) FROM runs WHERE config=?", (config,)).fetchone()
    return row[0] if row and row[0] is not None else None
