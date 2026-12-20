"""Run-folder persistence. The run folder is the source of truth; state.json is written atomically."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ava.models import Candidate, ExecResult, RunState, TaskSpec, TestSuite


def atomic_write(path: Path, text: str) -> None:
    """Write via a temp file in the same directory + os.replace (atomic on POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class RunStore:
    """Files of one run: state.json, spec_vN.json, suite_vN.json, candidates/, prompts/, results.jsonl..."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @classmethod
    def create(cls, runs_dir: Path, task_id: str) -> "RunStore":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = Path(runs_dir) / f"{stamp}_{task_id}"
        root, n = base, 2
        while root.exists():
            root = base.with_name(f"{base.name}_{n}")
            n += 1
        root.mkdir(parents=True)
        # Job manager hook (ava.jobs): a background run reports its id as soon as its folder exists.
        id_file = os.environ.get("AVA_RUN_ID_FILE")
        if id_file:
            atomic_write(Path(id_file), root.name)
        return cls(root)

    @classmethod
    def open(cls, runs_dir: Path, run_id: str) -> "RunStore":
        p = Path(run_id)
        root = p if p.is_dir() else Path(runs_dir) / run_id
        if not (root / "state.json").is_file():
            raise FileNotFoundError(f"no run '{run_id}' (looked for {root / 'state.json'})")
        return cls(root)

    @property
    def run_id(self) -> str:
        return self.root.name

    @property
    def capture_dir(self) -> Path:
        return self.root

    def save_state(self, state: RunState) -> None:
        atomic_write(self.root / "state.json", state.model_dump_json(indent=1))

    def load_state(self) -> RunState:
        return RunState.model_validate_json((self.root / "state.json").read_text())

    def save_spec(self, spec: TaskSpec) -> None:
        atomic_write(self.root / f"spec_v{spec.version}.json", spec.model_dump_json(indent=1))

    def save_suite(self, suite: TestSuite) -> None:
        atomic_write(self.root / f"suite_v{suite.version}.json", suite.model_dump_json(indent=1))

    def save_candidate(self, cand: Candidate) -> None:
        atomic_write(self.root / "candidates" / f"{cand.id}.py", cand.code)

    def candidate_path(self, cid: str) -> Path:
        return self.root / "candidates" / f"{cid}.py"

    def save_prompt(self, index: int, stage: str, agent: str, data: dict[str, Any]) -> None:
        atomic_write(self.root / "prompts" / f"{index:03d}_{stage}_{agent}.json", json.dumps(data, indent=1))

    def append_results(self, results: list[ExecResult]) -> None:
        with open(self.root / "results.jsonl", "a") as f:
            for r in results:
                f.write(r.model_dump_json() + "\n")

    def save_report(self, text: str) -> None:
        atomic_write(self.root / "report.md", text)


def list_runs(runs_dir: Path) -> list[Path]:
    """Run folders, newest first."""
    if not Path(runs_dir).is_dir():
        return []
    return sorted((p for p in Path(runs_dir).iterdir() if (p / "state.json").is_file()), reverse=True)
