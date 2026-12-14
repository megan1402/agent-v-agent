"""Phase 4: clarification batch, spec/suite versioning, resume, crash/kill/Ctrl-C recovery."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from ava.models import RunState, RunStateName, TestStatus

from helpers import ROOT, cli


def only_run(runs: Path) -> Path:
    (d,) = [p for p in runs.iterdir() if p.is_dir()]
    return d


def load(run_dir: Path) -> RunState:
    return RunState.model_validate_json((run_dir / "state.json").read_text())


def answer_flags(state: RunState) -> list[str]:
    """Answer by content, not by position: empty -> raise, whitespace -> reject, uppercase -> accept."""
    flags = []
    for q in state.clarifications:
        if q.id in state.mode["open_questions"]:
            pick = 1 if ("empty" in q.question or "uppercase" in q.question) else 2
            flags += ["--answer", f"{q.id}={pick}"]
    return flags


@pytest.fixture(scope="module")
def paused(tmp_path_factory):
    runs = tmp_path_factory.mktemp("runs")
    proc = cli("run", "examples/parse_duration", "--mock", "--unsafe-local", runs_dir=runs)
    return runs, proc


def test_pause_with_one_batch_and_exit_code_3(paused) -> None:
    runs, proc = paused
    assert proc.returncode == 3, proc.stdout[-2000:]
    assert proc.stdout.count("Questions for the task author (one batch)") == 1
    st = load(only_run(runs))
    assert st.current_state == RunStateName.AWAITING_CLARIFICATION
    assert len(st.mode["open_questions"]) == 3
    assert st.suite_versions and st.suite_versions[0].spec_version == 1  # suite versioned before the pause


def test_resume_before_answering_stays_paused(paused) -> None:
    runs, _ = paused
    run_id = only_run(runs).name
    shutil.copytree(runs / run_id, runs.parent / "copy_unanswered" / run_id)
    proc = cli("resume", run_id, runs_dir=runs.parent / "copy_unanswered")
    assert proc.returncode == 3


def test_clarify_then_resume_revises_spec_and_suite(paused) -> None:
    runs, _ = paused
    run_dir = only_run(runs)
    st = load(run_dir)
    proc = cli("clarify", run_dir.name, *answer_flags(st), runs_dir=runs)
    assert proc.returncode == 0, proc.stdout
    proc = cli("resume", run_dir.name, runs_dir=runs)
    assert proc.returncode == 0, proc.stdout[-3000:]
    st = load(run_dir)
    assert st.current_state == RunStateName.DONE
    assert (run_dir / "spec_v1.json").exists() and (run_dir / "spec_v2.json").exists()
    spec2 = st.spec_versions[-1]
    assert spec2.version == 2 and len(spec2.clarifications) == 3
    assert all(c.answer and c.spec_version_to == 2 for c in spec2.clarifications)
    assert st.spec_versions[0].clarifications == []  # versions are never edited
    assert {s.spec_version for s in st.suite_versions} == {1, 2}
    # every non-user test was re-adjudicated under spec v2
    for t in st.tests:
        assert any(a.spec_version == 2 for a in t.adjudication_history), t.id
    by_args = {(json.dumps(t.input.args), t.oracle.kind): t for t in st.tests}
    assert by_args[('[""]', "exact")].status == TestStatus.REJECTED     # "" -> 0 rejected after clarification
    assert by_args[('[""]', "raises")].status == TestStatus.ACCEPTED
    assert by_args[('["1H"]', "exact")].status == TestStatus.ACCEPTED
    # regression: re-investigating a probe whose derived test already exists must not mark it unresolved
    zero_probe = by_args[('["0s"]', "probe")]
    assert zero_probe.status == TestStatus.ACCEPTED and "investigated" in zero_probe.probe_outcome
    ws_probe = by_args[('[" 5m "]', "probe")]
    assert "investigated" in ws_probe.probe_outcome  # ambiguous under v1, settled by the clarification
    repaired = [c for c in st.candidates if c.origin == "repair"]
    assert {c.agent for c in repaired} == {"builder", "skeptic"}
    assert all(c.parent_ids and c.spec_version == 2 for c in repaired)
    ev = next(e for e in st.evaluations if e.candidate_id == st.best_candidate_id
              and e.suite_version == st.suite.version)
    assert ev.spec_version == 2 and not ev.failed


def test_clarify_interactive_prompt(tmp_path: Path) -> None:
    proc = cli("run", "examples/parse_duration", "--mock", "--unsafe-local", runs_dir=tmp_path)
    assert proc.returncode == 3
    run_dir = only_run(tmp_path)
    proc = cli("clarify", run_dir.name, runs_dir=tmp_path, input_text="1\n2\nmy own free-text answer\n")
    assert proc.returncode == 0, proc.stdout
    answers = [q.answer for q in load(run_dir).clarifications]
    assert answers[2] == "my own free-text answer" and all(answers)


@pytest.mark.parametrize("crash_after", ["ATTACK", "EXECUTE", "ADJUDICATE", "SYNTHESIZE", "VERIFY_ATTACK"])
def test_hard_crash_after_state_then_resume(tmp_path: Path, crash_after: str) -> None:
    proc = cli("run", "examples/parse_duration", "--mock", "--unsafe-local", "--non-interactive",
               runs_dir=tmp_path, env={"AVA_TEST_CRASH_AFTER": crash_after})
    assert proc.returncode == 137
    run_dir = only_run(tmp_path)
    assert load(run_dir).current_state.value == crash_after
    proc = cli("resume", run_dir.name, runs_dir=tmp_path)
    assert proc.returncode == 0, proc.stdout[-2000:]
    assert load(run_dir).current_state == RunStateName.DONE


def _spawn(tmp_path: Path, latency: str = "0.25") -> subprocess.Popen[str]:
    env = {**os.environ, "AVA_RUNS_DIR": str(tmp_path), "AVA_MOCK_LATENCY": latency}
    return subprocess.Popen([str(ROOT / "ava"), "run", "examples/parse_duration", "--mock", "--unsafe-local",
                             "--non-interactive"], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def _wait_for_state(tmp_path: Path, states: set[str], timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runs = [p for p in tmp_path.iterdir() if (p / "state.json").exists()] if tmp_path.exists() else []
        if runs:
            try:
                if load(runs[0]).current_state.value in states:
                    return
            except ValueError:
                pass
        time.sleep(0.05)
    raise AssertionError(f"never reached {states}")


def test_sigkill_mid_run_then_resume(tmp_path: Path) -> None:
    proc = _spawn(tmp_path)
    _wait_for_state(tmp_path, {"ADJUDICATE", "EVALUATE", "SYNTHESIZE"})
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)
    run_dir = only_run(tmp_path)
    assert load(run_dir).current_state not in (RunStateName.DONE, RunStateName.DONE_WITH_FAILURES)
    out = cli("resume", run_dir.name, runs_dir=tmp_path)
    assert out.returncode == 0, out.stdout[-2000:]
    assert load(run_dir).current_state == RunStateName.DONE


def test_ctrl_c_saves_resumable_cancelled_state(tmp_path: Path) -> None:
    proc = _spawn(tmp_path)
    _wait_for_state(tmp_path, {"GENERATE", "ATTACK"})
    time.sleep(0.1)
    proc.send_signal(signal.SIGINT)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 130, out[-2000:]
    assert "Cancelled" in out
    run_dir = only_run(tmp_path)
    st = load(run_dir)
    assert st.current_state == RunStateName.CANCELLED and st.resume_state is not None
    res = cli("resume", run_dir.name, runs_dir=tmp_path)
    assert res.returncode == 0, res.stdout[-2000:]
    assert load(run_dir).current_state == RunStateName.DONE


def test_resumable_from_state_json_alone(tmp_path: Path) -> None:
    proc = cli("run", "examples/parse_duration", "--mock", "--unsafe-local", "--non-interactive",
               runs_dir=tmp_path / "a", env={"AVA_TEST_CRASH_AFTER": "EVALUATE"})
    assert proc.returncode == 137
    src = only_run(tmp_path / "a")
    dst = tmp_path / "b" / src.name
    dst.mkdir(parents=True)
    shutil.copy(src / "state.json", dst / "state.json")  # nothing else
    res = cli("resume", src.name, runs_dir=tmp_path / "b")
    assert res.returncode == 0, res.stdout[-2000:]
    assert load(dst).current_state == RunStateName.DONE
    assert (dst / "report.md").exists()
