"""Background jobs (used by the MCP server): submit, progress, result, cancel.

A job is the ordinary command line (``python -m ava ask ...`` or ``python -m ava compete ...``) running in its own
process group, so nothing about how a run works changes, and a crash in a run cannot take the server down. The run
folder stays the source of truth: progress and results are read from it (``ask.json`` / ``state.json``) and from the
run's console log. Cancelling sends Ctrl-C (SIGINT), which the command line already handles by saving state.

Files: ``<runs>/_jobs/<token>.log|.id|...`` (console output, the run id handshake, the request/context the job was
given) and ``<runs>/<run_id>/job.json`` (pid, kind, arguments, log path).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from ava.config import REPO_ROOT

KINDS = ("ask", "compete")
START_TIMEOUT_S = 60.0
CANCEL_GRACE_S = 20.0
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
COMPETE_FINAL = ("DONE", "DONE_WITH_FAILURES", "FAILED", "BUDGET_EXHAUSTED", "CANCELLED", "AWAITING_CLARIFICATION")


class JobError(Exception):
    """The job could not be started, or does not exist."""


class Jobs:
    def __init__(self, runs_dir: Path, python: str = sys.executable, env: Optional[dict[str, str]] = None) -> None:
        self.runs_dir = Path(runs_dir)
        self.dir = self.runs_dir / "_jobs"
        self.python = python
        self.env = env
        self._procs: dict[str, subprocess.Popen[bytes]] = {}

    # ------------------------------------------------------------------ start
    def write_input(self, name: str, text: str) -> Path:
        """Save a request or context the job will read (runs/ is git-ignored)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / name
        path.write_text(text)
        return path

    def token(self) -> str:
        return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"

    async def start(self, kind: str, args: list[str], token: Optional[str] = None) -> str:
        """Start ``ava <kind> <args>`` in the background; return its run id once the run folder exists."""
        if kind not in KINDS:
            raise JobError(f"unknown job kind {kind!r}")
        token = token or self.token()
        self.dir.mkdir(parents=True, exist_ok=True)
        id_file, log = self.dir / f"{token}.id", self.dir / f"{token}.log"
        env = {**(self.env if self.env is not None else os.environ), "AVA_RUN_ID_FILE": str(id_file),
               "AVA_RUNS_DIR": str(self.runs_dir), "COLUMNS": "160", "NO_COLOR": "1", "TERM": "dumb"}
        with open(log, "wb") as out:
            proc = subprocess.Popen([self.python, "-m", "ava", kind, *args], cwd=REPO_ROOT, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True)
        deadline = time.monotonic() + START_TIMEOUT_S
        while not id_file.exists():
            if proc.poll() is not None:
                raise JobError(f"ava {kind} stopped before starting (exit {proc.returncode}):\n{tail(log, 15)}")
            if time.monotonic() > deadline:
                _signal(proc.pid, signal.SIGKILL)
                raise JobError(f"ava {kind} did not start within {START_TIMEOUT_S:.0f}s:\n{tail(log, 15)}")
            await asyncio.sleep(0.1)
        run_id = id_file.read_text().strip()
        self._procs[run_id] = proc
        job = {"run_id": run_id, "kind": kind, "pid": proc.pid, "args": args, "log": str(log),
               "started": time.time()}
        (self.runs_dir / run_id / "job.json").write_text(json.dumps(job, indent=1))
        return run_id

    # ------------------------------------------------------------------ inspect
    def job(self, run_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[\w.-]+", run_id or ""):
            raise JobError(f"not a job id: {run_id!r}")
        path = self.runs_dir / run_id / "job.json"
        if not path.is_file():
            raise JobError(f"no job {run_id!r} (list them with ava_jobs)")
        return json.loads(path.read_text())

    def running(self, job: dict[str, Any]) -> bool:
        proc = self._procs.get(job["run_id"])
        if proc is not None:
            return proc.poll() is None
        return _alive(job["pid"])  # started by an earlier server process

    def exit_code(self, job: dict[str, Any]) -> Optional[int]:
        proc = self._procs.get(job["run_id"])
        return proc.poll() if proc is not None else None

    def status(self, run_id: str) -> dict[str, Any]:
        job = self.job(run_id)
        root = self.runs_dir / run_id
        running = self.running(job)
        out: dict[str, Any] = {"job_id": run_id, "kind": job["kind"], "running": running,
                               "elapsed_s": round(time.time() - job["started"], 1)}
        if job["kind"] == "ask":
            out.update(_ask_status(root))
        else:
            out.update(_compete_status(root))
        out["recent_log"] = tail(Path(job["log"]), 12)
        if not running and not out.get("finished"):
            out["status"] = "interrupted"
            out["note"] = (f"the process ended (exit {self.exit_code(job)}) before the run finished; see "
                           "recent_log")
        return out

    async def wait(self, run_id: str, seconds: float) -> dict[str, Any]:
        """Status, waiting up to ``seconds`` for the job to finish (fewer polls from the client)."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            st = self.status(run_id)
            if not st["running"] or time.monotonic() >= deadline:
                return st
            await asyncio.sleep(1.0)

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.runs_dir.is_dir():
            return []
        out = []
        for p in sorted(self.runs_dir.glob("*/job.json"), reverse=True)[:limit]:
            try:
                st = self.status(p.parent.name)
            except (JobError, OSError, ValueError):
                continue
            out.append({k: st.get(k) for k in ("job_id", "kind", "status", "running", "phase", "cost_usd",
                                               "request")})
        return out

    # ------------------------------------------------------------------ cancel
    async def cancel(self, run_id: str) -> dict[str, Any]:
        job = self.job(run_id)
        if not self.running(job):
            return {**self.status(run_id), "cancel": "the job had already stopped"}
        _signal(job["pid"], signal.SIGINT)  # what Ctrl-C does: the run saves its state and stops
        how = "stopped with Ctrl-C (state saved)"
        deadline = time.monotonic() + CANCEL_GRACE_S
        while self.running(job) and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        for sig, label in ((signal.SIGTERM, "terminated"), (signal.SIGKILL, "killed")):
            if not self.running(job):
                break
            _signal(job["pid"], sig)
            how = f"{label} after Ctrl-C was ignored for {CANCEL_GRACE_S:.0f}s"
            await asyncio.sleep(2.0)
        return {**self.status(run_id), "cancel": how}


# --------------------------------------------------------------------------- readers


def tail(path: Path, n: int) -> str:
    try:
        lines = ANSI.sub("", Path(path).read_text(errors="replace")).splitlines()
    except OSError:
        return ""
    return "\n".join(line.rstrip() for line in lines[-n:])


def _ask_status(root: Path) -> dict[str, Any]:
    try:
        s = json.loads((root / "ask.json").read_text())
    except (OSError, ValueError):
        return {"status": "starting", "finished": False}
    b = s.get("budget", {})
    return {"status": s["status"], "finished": s["status"] in ("done", "done_with_failures", "failed",
                                                                 "cancelled", "budget_stopped"),
            "phase": s.get("phase"), "request": s["request"][:200], "models": s.get("models"),
            "progress": [p["msg"] for p in s.get("progress", [])[-8:]],
            "cost_usd": round(b.get("usage_reported_usd", 0.0), 4), "billed_usd": round(b.get("billed_usd", 0.0), 4),
            "budget_usd": b.get("max_cost_usd"), "incomplete": s.get("incomplete", [])}


def _compete_status(root: Path) -> dict[str, Any]:
    try:
        st = json.loads((root / "state.json").read_text())
    except (OSError, ValueError):
        return {"status": "starting", "finished": False}
    comp = st.get("mode", {}).get("competition") or {}
    b = st.get("budget", {})
    out = {"status": st["current_state"], "finished": st["current_state"] in COMPETE_FINAL,
           "phase": f"round {comp.get('round')}, {comp.get('phase')}" if comp else st["current_state"],
           "request": (st.get("spec_versions") or [{}])[-1].get("title", ""), "models": comp.get("models"),
           "cost_usd": round(b.get("usage_reported_usd", 0.0), 4), "billed_usd": round(b.get("billed_usd", 0.0), 4),
           "budget_usd": b.get("max_cost_usd")}
    rounds = comp.get("rounds") or []
    if rounds:
        last = rounds[-1]
        out["latest_round"] = {"round": last["round"], "scores": last.get("scores"),
                               "verified_failures": {k: len(v) for k, v in last.get("failures", {}).items()},
                               "incomplete": last.get("incomplete", [])}
    if comp.get("stop"):
        out["stop"] = comp["stop"]["detail"]
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie (finished, not yet reaped) is not running
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")
    except (OSError, subprocess.SubprocessError):
        return True


def _signal(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)  # the job's whole process group (its sandbox containers' clients included)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
