"""Docker runner: one ``docker run --rm`` per candidate per batch, heavily restricted.

Docker on macOS runs inside a Linux VM. This is reasonable for buggy/occasionally destructive
LLM code; it is NOT a boundary against a determined attacker (see SECURITY.md).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ava.execution.results import (HARNESS_PATH, DockerUnavailable, ExecLimits, InfraError,
                                   parse_supervisor_output, supervisor_config, wall_timeout_s)

IMAGE = "ava-sandbox:py312"
BASE_IMAGE = "python:3.12-slim"
DOCKERFILE = f"""FROM {BASE_IMAGE}
RUN useradd --create-home --uid 10001 sandbox
USER sandbox
WORKDIR /tmp
"""


async def _exec(*cmd: str, timeout: float = 60.0, stdin: bytes | None = None) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError as e:
        raise DockerUnavailable(f"docker binary not found: {cmd[0]}") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "timed out"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def docker_available(docker_bin: str = "docker") -> tuple[bool, str]:
    """True if the Docker daemon answers."""
    if shutil.which(docker_bin) is None and not Path(docker_bin).exists():
        return False, "docker CLI not installed"
    try:
        code, out, err = await _exec(docker_bin, "info", "--format", "{{.ServerVersion}}", timeout=15)
    except DockerUnavailable as e:
        return False, str(e)
    if code != 0:
        return False, (err.strip() or out.strip() or "docker info failed")[:300]
    return True, out.strip()


async def ensure_image(docker_bin: str = "docker") -> str:
    """Build ``ava-sandbox:py312`` only if missing. Returns the base image digest (if known)."""
    code, _, _ = await _exec(docker_bin, "image", "inspect", IMAGE, timeout=30)
    if code != 0:
        ctx = Path(tempfile.mkdtemp(prefix="ava-img-"))
        try:
            (ctx / "Dockerfile").write_text(DOCKERFILE)
            code, out, err = await _exec(docker_bin, "build", "-t", IMAGE, str(ctx), timeout=600)
            if code != 0:
                raise InfraError(f"docker build failed: {(err or out)[-500:]}")
        finally:
            shutil.rmtree(ctx, ignore_errors=True)
    code, out, _ = await _exec(docker_bin, "image", "inspect", BASE_IMAGE, "--format",
                               "{{index .RepoDigests 0}}", timeout=30)
    return out.strip() if code == 0 else ""


class DockerRunner:
    """Executes the harness inside a locked-down container."""

    name = "docker"

    def __init__(self, docker_bin: str = "docker", image: str = IMAGE, memory: str = "256m") -> None:
        self.docker_bin = docker_bin
        self.image = image
        self.memory = memory

    def command(self, workspace: Path, limits: ExecLimits, function: str, container: str) -> list[str]:
        cfg = supervisor_config(limits, function, "/ava/candidate.py", "/ava/tests.json", "/tmp/w")
        return [
            self.docker_bin, "run", "--rm", "-i", "--name", container,
            "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,size=16m,mode=1777",
            "--memory", self.memory, "--memory-swap", self.memory, "--cpus", "1", "--pids-limit", "64",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "sandbox",
            "-v", f"{HARNESS_PATH}:/ava/harness.py:ro",
            "-v", f"{workspace / 'candidate.py'}:/ava/candidate.py:ro",
            "-v", f"{workspace / 'tests.json'}:/ava/tests.json:ro",
            self.image, "python", "-I", "-B", "/ava/harness.py", "supervise", cfg,
        ]

    async def run_raw(self, workspace: Path, n_tests: int, limits: ExecLimits,
                      function: str, nonce: str) -> list[dict[str, Any]]:
        container = f"ava-{secrets.token_hex(6)}"
        cmd = self.command(workspace, limits, function, container)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as e:
            raise InfraError(f"docker binary not found: {self.docker_bin}") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate((nonce + "\n").encode()),
                                              timeout=wall_timeout_s(n_tests, limits))
        except (asyncio.TimeoutError, asyncio.CancelledError) as e:
            await _exec(self.docker_bin, "kill", container, timeout=20)
            proc.kill()
            await proc.wait()
            if isinstance(e, asyncio.CancelledError):
                raise
            raise InfraError("container exceeded host wall timeout and was killed") from e
        text = out.decode(errors="replace")
        if proc.returncode != 0:
            raise InfraError(f"container exited {proc.returncode}: {err.decode(errors='replace')[-300:]}")
        ids = [t["id"] for t in json.loads((workspace / "tests.json").read_text())]
        return parse_supervisor_output(text, nonce, ids)
