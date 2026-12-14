"""Execution of candidate code. Knows nothing about LLMs."""

from __future__ import annotations

from ava.execution.docker_runner import DockerRunner, docker_available, ensure_image
from ava.execution.local_runner import LocalRunner
from ava.execution.results import DockerUnavailable, ExecLimits, InfraError, Runner, run_and_judge

REFUSAL = (
    "Docker is not available ({reason}), so candidate code cannot be executed in the sandbox.\n"
    "Options:\n"
    "  1. Start Docker (e.g. open Docker Desktop) and re-run; the image ava-sandbox:py312 is built "
    "automatically.\n"
    "  2. Re-run with --unsafe-local to execute on this machine WITHOUT a sandbox. Only do this "
    "with mock fixtures or code you have reviewed yourself."
)


async def select_runner(unsafe_local: bool, docker_bin: str = "docker") -> Runner:
    """Docker runner if available; the unsafe local runner ONLY when explicitly requested.

    Never falls back to local execution automatically.
    """
    if unsafe_local:
        return LocalRunner()
    ok, reason = await docker_available(docker_bin)
    if not ok:
        raise DockerUnavailable(REFUSAL.format(reason=reason))
    await ensure_image(docker_bin)
    return DockerRunner(docker_bin=docker_bin)


__all__ = ["DockerRunner", "LocalRunner", "DockerUnavailable", "ExecLimits", "InfraError", "Runner",
           "run_and_judge", "select_runner", "docker_available", "ensure_image", "REFUSAL"]
