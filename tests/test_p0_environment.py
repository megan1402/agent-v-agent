"""Phase 0: environment and skeleton behave as specified."""

import json
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_bootstrap_second_run_is_fast_and_does_no_pip_work() -> None:
    subprocess.run([str(ROOT / "scripts/bootstrap.sh")], check=True, capture_output=True)
    start = time.monotonic()
    proc = subprocess.run([str(ROOT / "scripts/bootstrap.sh")], check=True, capture_output=True, text=True)
    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert "up to date" in proc.stderr
    assert "pip" not in proc.stderr.lower() and "installing" not in proc.stderr.lower()


def test_bootstrap_installs_the_mcp_extra_and_updates_older_environments(tmp_path: Path) -> None:
    """Regression: only [dev] was installed, so the MCP server could not start on a fresh clone."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/bootstrap.sh", tmp_path / "scripts/bootstrap.sh")
    shutil.copy(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    python = tmp_path / ".venv/bin/python"  # a stand-in that records its arguments: no real install
    python.parent.mkdir(parents=True)
    calls = tmp_path / "calls.txt"
    python.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    python.chmod(0o755)

    def bootstrap() -> None:
        subprocess.run([str(tmp_path / "scripts/bootstrap.sh")], check=True, capture_output=True)

    bootstrap()
    installs = calls.read_text().splitlines()
    assert len(installs) == 1 and installs[0].endswith("[dev,mcp]")
    bootstrap()
    assert len(calls.read_text().splitlines()) == 1  # nothing changed: no second install

    # an environment set up by the old script has a hash of pyproject.toml only: it must be updated
    old = subprocess.run(["shasum", "-a", "256", str(tmp_path / "pyproject.toml")], check=True,
                         capture_output=True, text=True).stdout.split()[0]
    (tmp_path / ".venv/.deps-hash").write_text(old + "\n")
    bootstrap()
    assert len(calls.read_text().splitlines()) == 2


def test_wrapper_help_works() -> None:
    proc = subprocess.run([str(ROOT / "ava"), "--help"], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0
    assert "Usage" in proc.stdout


def test_vscode_files_present_and_valid() -> None:
    settings = json.loads((ROOT / ".vscode/settings.json").read_text())
    assert settings["python.defaultInterpreterPath"] == "${workspaceFolder}/.venv/bin/python"
    assert settings["python.terminal.activateEnvironment"] is True
    assert settings["python.testing.pytestEnabled"] is True
    tasks = json.loads((ROOT / ".vscode/tasks.json").read_text())
    boot = [t for t in tasks["tasks"] if t["label"] == "bootstrap"][0]
    assert boot["runOptions"] == {"runOn": "folderOpen"}
    launch = json.loads((ROOT / ".vscode/launch.json").read_text())
    names = " ".join(c["name"] for c in launch["configurations"])
    assert "pytest" in names and "mock" in names


def test_gitignore_covers_secrets_and_artifacts() -> None:
    lines = (ROOT / ".gitignore").read_text().split()
    for needed in [".venv/", ".env", "runs/", "__pycache__/", ".pytest_cache/"]:
        assert needed in lines
