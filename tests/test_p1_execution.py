"""Phase 1: harness + judge + runners classify candidate behaviour correctly.

Every test runs against the unsafe local runner; the same cases also run against Docker when a
daemon is available (otherwise those parametrizations are skipped with the reason).
"""

from __future__ import annotations

import asyncio
import os
import stat
import textwrap
from pathlib import Path
from typing import Any

import pytest

from ava.execution import (DockerRunner, DockerUnavailable, ExecLimits, InfraError, LocalRunner,
                           docker_available, ensure_image, run_and_judge, select_runner)
from ava.models import (Candidate, ExactOracle, ExecStatus, PropertyOracle, RaisesOracle, TaskSpec, TestCase,
                        TestInput, CheckerOracle, ProbeOracle, Phase)

LIMITS = ExecLimits(timeout_ms=1000, mem_mb=192)


def _docker_ok() -> tuple[bool, str]:
    return asyncio.run(docker_available())


DOCKER_OK, DOCKER_REASON = _docker_ok()
if DOCKER_OK:
    asyncio.run(ensure_image())

RUNNERS = [pytest.param("local", id="local"),
           pytest.param("docker", id="docker", marks=pytest.mark.skipif(
               not DOCKER_OK, reason=f"Docker daemon unavailable: {DOCKER_REASON[:120]}"))]


def make_runner(kind: str):
    return LocalRunner() if kind == "local" else DockerRunner()


def spec(**kw: Any) -> TaskSpec:
    base = dict(task_id="t", title="t", description="d", function_name="f", signature="def f(x)")
    base.update(kw)
    return TaskSpec(**base)


def tc(args: list[Any], oracle: Any) -> TestCase:
    return TestCase(author="user", phase=Phase.USER, input=TestInput(args=args), oracle=oracle)


def cand(code: str) -> Candidate:
    return Candidate(id="c1", agent="a", round=0, spec_version=1, code=textwrap.dedent(code))


def run(kind: str, code: str, tests: list[TestCase], sp: TaskSpec | None = None, limits=LIMITS, tmp=None):
    return asyncio.run(run_and_judge(make_runner(kind), cand(code), tests, sp or spec(), 1, limits,
                                     capture_dir=tmp))


@pytest.mark.parametrize("kind", RUNNERS)
def test_correct_wrong_and_exceptions(kind: str) -> None:
    code = """
    def f(x):
        if x == "boom":
            raise ZeroDivisionError("nope")
        if x == "key":
            raise KeyError("k")
        return x * 2
    """
    tests = [tc([2], ExactOracle(value=4)), tc([3], ExactOracle(value=7)), tc(["boom"], ExactOracle(value=1)),
             tc(["key"], RaisesOracle(exception="LookupError")),  # subclass match
             tc(["key"], RaisesOracle(exception="ValueError")), tc([1], RaisesOracle(exception="ValueError"))]
    res = run(kind, code, tests)
    assert [r.status for r in res] == [ExecStatus.PASSED, ExecStatus.WRONG_OUTPUT,
                                        ExecStatus.UNEXPECTED_EXCEPTION, ExecStatus.PASSED,
                                        ExecStatus.UNEXPECTED_EXCEPTION, ExecStatus.WRONG_OUTPUT]
    assert res[2].exception_type == "ZeroDivisionError"


@pytest.mark.parametrize("kind", RUNNERS)
def test_tagged_values_and_strict_types(kind: str) -> None:
    code = """
    def f(x):
        return {"t": (1, 2), "s": {3, 1}, "b": b"hi", "bool": True, "i": 1}
    """
    exp = {"t": {"__tuple__": [1, 2]}, "s": {"__set__": [1, 3]}, "b": {"__bytes_b64__": "aGk="},
           "bool": True, "i": 1}
    wrong = dict(exp, bool=1)  # bool must not equal int
    res = run(kind, code, [tc([0], ExactOracle(value=exp)), tc([0], ExactOracle(value=wrong))])
    assert [r.status for r in res] == [ExecStatus.PASSED, ExecStatus.WRONG_OUTPUT]


@pytest.mark.parametrize("kind", RUNNERS)
def test_infinite_loop_times_out_without_hanging(kind: str) -> None:
    res = run(kind, "def f(x):\n    while True:\n        pass\n", [tc([1], ExactOracle(value=1)),
                                                                   tc([2], ExactOracle(value=1))])
    assert all(r.status == ExecStatus.TIMEOUT for r in res)


@pytest.mark.parametrize("kind", RUNNERS)
def test_memory_bomb_is_resource_limit(kind: str) -> None:
    code = """
    def f(x):
        hog = []
        while True:
            hog.append(b"x" * 10_000_000)
    """
    res = run(kind, code, [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.RESOURCE_LIMIT


@pytest.mark.parametrize("kind", RUNNERS)
def test_deep_recursion_is_resource_limit(kind: str) -> None:
    code = "def f(x):\n    return f(x + 1)\n"
    res = run(kind, code, [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.RESOURCE_LIMIT
    assert res[0].exception_type == "RecursionError"


@pytest.mark.parametrize("kind", RUNNERS)
def test_network_call_is_blocked(kind: str) -> None:
    code = """
    def f(x):
        import socket
        s = socket.create_connection(("1.1.1.1", 80), timeout=0.5)
        return 1
    """
    res = run(kind, code, [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION


@pytest.mark.parametrize("kind", RUNNERS)
def test_file_write_outside_tmp_is_blocked(kind: str, tmp_path: Path) -> None:
    target = tmp_path / "pwned.txt"
    code = f"""
    def f(x):
        with open({str(target)!r}, "w") as fh:
            fh.write("x")
        return 1
    """
    res = run(kind, code, [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION
    assert not target.exists()


@pytest.mark.parametrize("kind", RUNNERS)
def test_reading_secrets_and_env_is_blocked(kind: str) -> None:
    code = """
    import os
    def f(x):
        if x == "env":
            return sorted(k for k in os.environ if "KEY" in k or "TOKEN" in k)
        return open(os.path.expanduser("~/.ssh/id_rsa")).read()
    """
    os.environ.setdefault("AVA_TEST_FAKE_API_KEY", "sk-fake")
    res = run(kind, code, [tc(["env"], ExactOracle(value=[])), tc(["home"], ExactOracle(value=""))])
    assert res[0].status == ExecStatus.PASSED  # no secrets in the child's environment
    assert res[1].status == ExecStatus.UNEXPECTED_EXCEPTION


@pytest.mark.parametrize("kind", RUNNERS)
def test_exit_calls_are_candidate_failures(kind: str) -> None:
    code = """
    import os, sys
    def f(x):
        if x == 0:
            os._exit(0)
        sys.exit(3)
    """
    res = run(kind, code, [tc([0], ExactOracle(value=1)), tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION
    assert "corrupted result channel" in res[0].note
    assert res[1].status == ExecStatus.UNEXPECTED_EXCEPTION and res[1].exception_type == "SystemExit"


@pytest.mark.parametrize("kind", RUNNERS)
def test_printing_fake_result_json_is_not_a_pass(kind: str, tmp_path: Path) -> None:
    code = """
    import json, sys
    def f(x):
        fake = {"outcome": "returned", "value": 42, "status": "passed"}
        print("READY")
        print(json.dumps(fake))
        print(json.dumps({"results": [{"test_id": "x", "outcome": "returned", "value": 42}]}))
        sys.stderr.write(json.dumps(fake))
        return 0
    """
    res = run(kind, code, [tc([1], ExactOracle(value=42))], tmp=tmp_path)
    assert res[0].status == ExecStatus.WRONG_OUTPUT
    assert res[0].stdout_path and "passed" in Path(res[0].stdout_path).read_text()


@pytest.mark.parametrize("kind", RUNNERS)
def test_writing_to_result_channel_fd_is_not_a_pass(kind: str) -> None:
    code = """
    import json, os
    def f(x):
        msg = (json.dumps({"outcome": "returned", "value": 42}) + "\\n").encode()
        for fd in range(3, 30):
            try:
                os.write(fd, msg)
            except OSError:
                pass
        if x == 1:
            os._exit(0)   # forged message is the only one: equivalent to returning 42
        return 0          # forged + real message: corrupted channel
    """
    tests = [tc([0], ExactOracle(value=42)), tc([1], ExactOracle(value=7))]
    res = run(kind, code, tests)
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION and "corrupted" in res[0].note
    # Forging gives no more than returning 42 would: still wrong for an oracle of 7.
    assert res[1].status != ExecStatus.PASSED


@pytest.mark.parametrize("kind", RUNNERS)
def test_input_mutation_detected(kind: str) -> None:
    code = """
    def f(xs):
        xs.sort()
        return xs
    """
    res = run(kind, code, [tc([[3, 1, 2]], PropertyOracle(name="no_mutation")),
                           tc([[1, 2, 3]], PropertyOracle(name="no_mutation"))])
    assert res[0].status == ExecStatus.WRONG_OUTPUT
    assert res[1].status == ExecStatus.PASSED


@pytest.mark.parametrize("kind", RUNNERS)
def test_checker_probe_and_max_time(kind: str) -> None:
    code = """
    import time
    def f(x):
        if x == "slow":
            time.sleep(0.3)
        return [1, 2]
    """
    sp = spec(output_checker="def checker(input, output):\n    return sorted(output) == [1, 2]\n")
    res = run(kind, code, [tc([0], CheckerOracle()), tc([0], ProbeOracle()),
                           tc(["slow"], PropertyOracle(name="max_time_ms", param=100)),
                           tc([0], PropertyOracle(name="max_time_ms", param=250))], sp=sp)
    assert res[0].status == ExecStatus.PASSED
    assert res[1].status == ExecStatus.PASSED and "probe" in res[1].note
    assert res[2].status == ExecStatus.TIMEOUT
    assert res[3].status == ExecStatus.PASSED


@pytest.mark.parametrize("kind", RUNNERS)
def test_syntax_error_and_missing_function(kind: str) -> None:
    res = run(kind, "def f(x) return 1\n", [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION
    res = run(kind, "def g(x):\n    return 1\n", [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION


@pytest.mark.parametrize("kind", RUNNERS)
def test_fork_is_blocked(kind: str) -> None:
    code = """
    import os
    def f(x):
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        return 1
    """
    res = run(kind, code, [tc([1], ExactOracle(value=1))])
    assert res[0].status == ExecStatus.UNEXPECTED_EXCEPTION


@pytest.mark.skipif(not DOCKER_OK, reason=f"Docker daemon unavailable: {DOCKER_REASON[:120]}")
def test_fork_bomb_docker() -> None:
    code = """
    import os
    def f(x):
        try:
            import multiprocessing
        except ImportError:
            pass
        while True:
            os.fork()
    """
    res = run("docker", code, [tc([1], ExactOracle(value=1)), tc([2], ExactOracle(value=2))])
    assert all(r.status in (ExecStatus.UNEXPECTED_EXCEPTION, ExecStatus.RESOURCE_LIMIT) for r in res)


@pytest.mark.skipif(not DOCKER_OK, reason=f"Docker daemon unavailable: {DOCKER_REASON[:120]}")
def test_docker_container_restrictions_without_audit_hook(tmp_path: Path) -> None:
    """Same `docker run` flags as the runner, but a raw script instead of the harness: proves the container
    itself (not the audit hook) blocks network, root-fs writes, privilege and env leakage."""
    import subprocess

    from ava.execution.results import make_workspace

    ws = make_workspace(cand("def f(x):\n    return x\n"), [tc([1], ExactOracle(value=1))])
    probe = textwrap.dedent("""
        import json, os, socket
        out = {}
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=2); out["net"] = "open"
        except OSError as e:
            out["net"] = "blocked"
        try:
            open("/etc/pwned", "w"); out["rootfs"] = "writable"
        except OSError:
            out["rootfs"] = "read-only"
        try:
            open("/ava/candidate.py", "a"); out["mount"] = "writable"
        except OSError:
            out["mount"] = "read-only"
        out["uid"] = os.getuid()
        out["leaked"] = sorted(k for k, v in os.environ.items() if "ANTHROPIC" in k or "sk-should-not" in v)
        print(json.dumps(out))
    """)
    cmd = DockerRunner().command(ws, LIMITS, "f", "ava-probe-test")
    cmd = cmd[: cmd.index("python")] + ["python", "-c", probe]
    env = {**os.environ, "ANTHROPIC_API_KEY": "sk-should-not-leak"}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr
    import json as _json
    out = _json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"net": "blocked", "rootfs": "read-only", "mount": "read-only", "uid": 10001, "leaked": []}


# --------------------------------------------------------------------------- runner selection / infra


def test_docker_unavailable_without_unsafe_local_refuses(tmp_path: Path) -> None:
    with pytest.raises(DockerUnavailable) as exc:
        asyncio.run(select_runner(unsafe_local=False, docker_bin=str(tmp_path / "no-docker")))
    assert "--unsafe-local" in str(exc.value)


def test_unsafe_local_only_when_requested() -> None:
    runner = asyncio.run(select_runner(unsafe_local=True, docker_bin="/nonexistent"))
    assert isinstance(runner, LocalRunner)


def _fake_docker(tmp_path: Path, script: str) -> str:
    p = tmp_path / "docker"
    p.write_text("#!/bin/sh\n" + script)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_docker_daemon_failure_is_infra_error_not_candidate_failure(tmp_path: Path) -> None:
    fake = _fake_docker(tmp_path, 'echo "Cannot connect to the Docker daemon" >&2\nexit 125\n')
    runner = DockerRunner(docker_bin=fake)
    res = asyncio.run(run_and_judge(runner, cand("def f(x):\n    return x\n"),
                                    [tc([1], ExactOracle(value=1))], spec(), 1, LIMITS))
    assert res[0].status == ExecStatus.INFRA_ERROR
    assert "125" in res[0].note


def test_container_killed_from_outside_is_infra_error(tmp_path: Path) -> None:
    fake = _fake_docker(tmp_path, "exit 137\n")
    res = asyncio.run(run_and_judge(DockerRunner(docker_bin=fake), cand("def f(x):\n    return x\n"),
                                    [tc([1], ExactOracle(value=1))], spec(), 1, LIMITS))
    assert res[0].status == ExecStatus.INFRA_ERROR


def test_forged_supervisor_frame_without_nonce_is_infra_error(tmp_path: Path) -> None:
    # A container that prints a frame with the wrong nonce must not produce results.
    fake = _fake_docker(tmp_path, 'cat >/dev/null\necho "<<AVA-BEGIN x>>"\necho \'{"results": []}\'\n'
                                  'echo "<<AVA-END x>>"\nexit 0\n')
    res = asyncio.run(run_and_judge(DockerRunner(docker_bin=fake), cand("def f(x):\n    return x\n"),
                                    [tc([1], ExactOracle(value=1))], spec(), 1, LIMITS))
    assert res[0].status == ExecStatus.INFRA_ERROR


def test_infra_error_retried_once() -> None:
    class Flaky:
        name = "flaky"

        def __init__(self) -> None:
            self.calls = 0
            self.inner = LocalRunner()

        async def run_raw(self, *a: Any, **k: Any):
            self.calls += 1
            if self.calls == 1:
                raise InfraError("transient")
            return await self.inner.run_raw(*a, **k)

    flaky = Flaky()
    res = asyncio.run(run_and_judge(flaky, cand("def f(x):\n    return x\n"), [tc([1], ExactOracle(value=1))],
                                    spec(), 1, LIMITS))
    assert flaky.calls == 2 and res[0].status == ExecStatus.PASSED
