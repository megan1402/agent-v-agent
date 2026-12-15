"""SQLite index (stdlib sqlite3) built FROM the run folders, which remain the source of truth.

Re-running :func:`build` on the same folders rebuilds the same tables from scratch.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ava.bench.metrics import run_metrics
from ava.models import RunState

SCHEMA = """
CREATE TABLE runs (run_dir TEXT PRIMARY KEY, config TEXT, repeat INTEGER, task_id TEXT, workflow TEXT,
                   final_state TEXT, best_candidate TEXT, candidates INTEGER, failure_clusters INTEGER,
                   regression_rate REAL, rejected_generated_rate REAL, ambiguity_rate REAL, tokens INTEGER,
                   token_target INTEGER, estimated_usd REAL, usage_usd REAL, latency_s REAL,
                   heldout_pass_all INTEGER, heldout_pass_rate REAL, hidden_usable INTEGER,
                   invalid_generated_rate REAL);
CREATE TABLE labels (run_dir TEXT, test_id TEXT, truly_valid INTEGER, accepted INTEGER);
"""


def build(bench_dir: Path) -> Path:
    """Index every ``<bench_dir>/runs/<config>/rep<k>/<run>/`` that has state.json + heldout.json."""
    db = bench_dir / "index.sqlite"
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    for state_file in sorted(bench_dir.glob("runs/*/rep*/*/state.json")):
        run_dir = state_file.parent
        held = run_dir / "heldout.json"
        if not held.exists():
            continue
        st = RunState.model_validate_json(state_file.read_text())
        h: dict[str, Any] = json.loads(held.read_text())
        m = run_metrics(st, h["latency_s"])
        labels = h["labels"]
        invalid = (sum(1 for x in labels if not x["truly_valid"]) / len(labels)) if labels else None
        con.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(run_dir), run_dir.parents[1].name, int(run_dir.parent.name[3:]), h["task_id"],
             st.mode.get("workflow", "adversarial"), m["final_state"], st.best_candidate_id, m["candidates"],
             m["failure_clusters"], m["regression_rate"], m["rejected_generated_rate"], m["ambiguity_rate"],
             m["tokens"], st.mode.get("token_target"), m["estimated_usd"], m["usage_usd"], m["latency_s"],
             int(h["pass_all"]), h["pass_rate"], h["usable_hidden"], invalid))
        con.executemany("INSERT INTO labels VALUES (?,?,?,?)",
                        [(str(run_dir), x["test_id"], int(x["truly_valid"]), int(x["accepted"])) for x in labels])
    con.commit()
    con.close()
    return db
