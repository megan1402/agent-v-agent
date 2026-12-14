"""Shared execution plumbing: runner protocol, supervisor-output parsing, run+judge with retries."""

from __future__ import annotations

import json
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Protocol

from ava.execution.judge import judge
from ava.models import Candidate, ExecResult, ExecStatus, TaskSpec, TestCase

HARNESS_PATH = Path(__file__).with_name("harness.py")
STARTUP_MS = 5000


class InfraError(Exception):
    """Execution infrastructure failed (not the candidate's fault)."""


class DockerUnavailable(InfraError):
    """Docker is not usable and --unsafe-local was not given."""


@dataclass
class ExecLimits:
    timeout_ms: int = 2000
    mem_mb: int = 192
    recursion_limit: int = 3000
    startup_ms: int = STARTUP_MS

    @classmethod
    def for_spec(cls, spec: TaskSpec, **overrides: Any) -> "ExecLimits":
        lim = cls(**overrides)
        if spec.performance and spec.performance.max_ms_per_call:
            lim.timeout_ms = int(spec.performance.max_ms_per_call)
        return lim


class Runner(Protocol):
    name: str

    async def run_raw(self, workspace: Path, n_tests: int, limits: ExecLimits,
                      function: str, nonce: str) -> list[dict[str, Any]]:
        """Run the supervisor on a prepared workspace and return raw outcomes. Raises InfraError."""
        ...


def make_workspace(candidate: Candidate, tests: list[TestCase]) -> Path:
    """Write candidate.py and tests.json (inputs only, NEVER oracles) into a fresh temp dir."""
    ws = Path(tempfile.mkdtemp(prefix="ava-ws-"))
    (ws / "candidate.py").write_text(candidate.code)
    payload = [{"id": t.id, "args": t.input.args, "kwargs": t.input.kwargs} for t in tests]
    (ws / "tests.json").write_text(json.dumps(payload))
    (ws / "work").mkdir()
    ws.chmod(0o755)
    (ws / "work").chmod(0o777)
    return ws


def parse_supervisor_output(stdout: str, nonce: str, expected_ids: list[str]) -> list[dict[str, Any]]:
    """Extract the nonce-framed result document. Missing/forged frames -> InfraError."""
    begin, end = f"<<AVA-BEGIN {nonce}>>\n", f"\n<<AVA-END {nonce}>>"
    if stdout.count(begin) != 1 or stdout.count(end) != 1:
        raise InfraError("supervisor produced no (or several) result frames")
    body = stdout.split(begin, 1)[1].split(end, 1)[0]
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise InfraError(f"supervisor result frame is not JSON: {e}") from e
    results = doc.get("results")
    if not isinstance(results, list) or [r.get("test_id") for r in results] != expected_ids:
        raise InfraError("supervisor results do not match the requested tests")
    return results


def new_nonce() -> str:
    return secrets.token_hex(16)


async def run_and_judge(runner: Runner, candidate: Candidate, tests: list[TestCase], spec: TaskSpec,
                        suite_version: int, limits: ExecLimits, capture_dir: Optional[Path] = None,
                        retries: int = 1) -> list[ExecResult]:
    """Execute ``tests`` against ``candidate`` and judge them on the host.

    Infra failures are retried ``retries`` times; if they persist every result is ``infra_error``
    (never counted against the candidate).
    """
    if not tests:
        return []
    ws = make_workspace(candidate, tests)
    last_error = ""
    try:
        raws: Optional[list[dict[str, Any]]] = None
        for _attempt in range(retries + 1):
            try:
                raws = await runner.run_raw(ws, len(tests), limits, spec.function_name, new_nonce())
                break
            except InfraError as e:
                last_error = str(e)
                shutil.rmtree(ws / "work", ignore_errors=True)
                (ws / "work").mkdir()
                (ws / "work").chmod(0o777)
        if raws is None:
            return [ExecResult(candidate_id=candidate.id, test_id=t.id, suite_version=suite_version,
                               status=ExecStatus.INFRA_ERROR, note=f"{runner.name}: {last_error}"[:500])
                    for t in tests]
        out: list[ExecResult] = []
        for t, raw in zip(tests, raws, strict=True):
            res = judge(raw, t, spec, candidate.id, suite_version)
            if capture_dir is not None:
                res.stdout_path, res.stderr_path = _write_captures(capture_dir, candidate.id, t.id, raw)
            out.append(res)
        return out
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def _write_captures(capture_dir: Path, cid: str, tid: str, raw: dict[str, Any]) -> tuple[Optional[str], ...]:
    paths: list[Optional[str]] = []
    for kind in ("stdout", "stderr"):
        text = raw.get(kind) or ""
        if not text:
            paths.append(None)
            continue
        d = capture_dir / kind
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{cid}__{tid}.txt"
        p.write_text(text)
        paths.append(str(p))
    return tuple(paths)


def supervisor_config(limits: ExecLimits, function: str, candidate: str, tests: str, workdir: str) -> str:
    return json.dumps({"timeout_ms": limits.timeout_ms, "mem_mb": limits.mem_mb,
                       "recursion_limit": limits.recursion_limit, "startup_ms": limits.startup_ms,
                       "function": function, "candidate": candidate, "tests": tests, "workdir": workdir})


def wall_timeout_s(n_tests: int, limits: ExecLimits) -> float:
    return n_tests * (limits.timeout_ms + limits.startup_ms + 2500) / 1000.0 + 30.0
