"""UNSAFE local runner: same harness + judge, via a ``python -I`` subprocess with resource limits.

THIS IS NOT A SANDBOX. It only runs with the explicit ``--unsafe-local`` flag and is meant for
trusted development fixtures (mock providers) or code you have reviewed yourself. Candidate code
runs as your user, on your machine; the audit hook and limits are best-effort guard rails only.
It is never used as an automatic fallback for Docker.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any

from ava.execution.results import (HARNESS_PATH, ExecLimits, InfraError, parse_supervisor_output,
                                   supervisor_config, wall_timeout_s)

WARNING = ("WARNING: --unsafe-local runs LLM-generated code directly on this machine. "
           "It is NOT a sandbox. Use it only with mock fixtures or code you have reviewed.")


class LocalRunner:
    """Runs the supervisor as a local subprocess (no isolation beyond rlimits + audit hook)."""

    name = "unsafe-local"

    def __init__(self, python: str | None = None) -> None:
        self.python = python or sys.executable

    async def run_raw(self, workspace: Path, n_tests: int, limits: ExecLimits,
                      function: str, nonce: str) -> list[dict[str, Any]]:
        cfg = supervisor_config(limits, function, str(workspace / "candidate.py"),
                                str(workspace / "tests.json"), str(workspace / "work"))
        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}  # never the API key
        proc = await asyncio.create_subprocess_exec(
            self.python, "-I", "-B", str(HARNESS_PATH), "supervise", cfg,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(workspace), env=env, start_new_session=True)
        try:
            out, err = await asyncio.wait_for(proc.communicate((nonce + "\n").encode()),
                                              timeout=wall_timeout_s(n_tests, limits))
        except asyncio.TimeoutError as e:
            _killpg(proc.pid)
            await proc.wait()
            raise InfraError("local supervisor exceeded wall timeout") from e
        except asyncio.CancelledError:
            _killpg(proc.pid)
            raise
        if proc.returncode != 0:
            raise InfraError(f"local supervisor exited {proc.returncode}: {err.decode(errors='replace')[-300:]}")
        expected = [t["id"] for t in _load_ids(workspace)]
        return parse_supervisor_output(out.decode(errors="replace"), nonce, expected)


def _load_ids(workspace: Path) -> list[dict[str, Any]]:
    import json

    return json.loads((workspace / "tests.json").read_text())


def _killpg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
