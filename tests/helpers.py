"""Test helpers: drive runs in-process with mock providers and the unsafe local runner."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any, Optional

from ava.config import AppConfig, apply_mock, load_config
from ava.execution import LocalRunner
from ava.models import RunState, RunStateName
from ava.orchestrator import Orchestrator, new_state
from ava.providers.mock import MockProvider
from ava.store import RunStore
from ava.tasks import load_task

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def mock_config(**overrides: Any) -> AppConfig:
    cfg = apply_mock(load_config(env={}))
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


async def _runner() -> LocalRunner:
    return LocalRunner()


def start(task_dir: Path, runs_dir: Path, interactive: bool = False, cfg: Optional[AppConfig] = None,
          fixtures: Optional[Path] = None, agents: tuple[str, ...] = ("builder", "skeptic"),
          mode: Optional[dict[str, Any]] = None) -> tuple[Orchestrator, MockProvider]:
    cfg = cfg or mock_config()
    spec = load_task(task_dir)
    store = RunStore.create(runs_dir, spec.task_id)
    state = new_state(store.run_id, spec, task_dir, cfg, list(agents),
                      {"mock": True, "unsafe_local": True, "non_interactive": not interactive, **(mode or {})})
    provider = MockProvider(fixtures or task_dir / "mock")
    return Orchestrator(state, store, cfg, {"mock": provider}, _runner, interactive=interactive), provider


def start_hunt(file: Path, runs_dir: Path, interactive: bool = False, repair: bool = False,
               cfg: Optional[AppConfig] = None, fixtures: Optional[Path] = None, function: Optional[str] = None,
               agents: tuple[str, ...] = ("builder", "skeptic")) -> tuple[Orchestrator, MockProvider]:
    from ava.hunt import new_hunt_state
    from ava.target import load_target

    cfg = cfg or mock_config()
    target = load_target(file, function)
    store = RunStore.create(runs_dir, target.spec.task_id)
    fixtures = fixtures or target.path.parent / "mock"
    state = new_hunt_state(store.run_id, target, cfg, list(agents), repair,
                           {"mock": True, "unsafe_local": True, "non_interactive": not interactive}, fixtures)
    provider = MockProvider(fixtures)
    return Orchestrator(state, store, cfg, {"mock": provider}, _runner, interactive=interactive), provider


def resume(store_root: Path, interactive: bool = True, cfg: Optional[AppConfig] = None,
           fixtures: Optional[Path] = None) -> tuple[Orchestrator, MockProvider]:
    store = RunStore(store_root)
    state = store.load_state()
    provider = MockProvider(fixtures or Path(state.mode.get("mock_dir") or Path(state.task_dir) / "mock"))
    return Orchestrator(state, store, cfg or mock_config(), {"mock": provider}, _runner,
                        interactive=interactive), provider


def run(orch: Orchestrator) -> RunStateName:
    return asyncio.run(orch.run())


def cli(*args: str, runs_dir: Path, env: Optional[dict[str, str]] = None, timeout: float = 240,
        input_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    e = {**os.environ, "AVA_RUNS_DIR": str(runs_dir), "COLUMNS": "200", **(env or {})}
    return subprocess.run([str(ROOT / "ava"), *args], capture_output=True, text=True, timeout=timeout, env=e,
                          cwd=ROOT, input=input_text)


def stage_requests(provider: MockProvider, stage: str, agent: Optional[str] = None) -> list[Any]:
    """The requests a mock provider received for one stage (and agent)."""
    return [r for r in provider.requests if r.meta.get("stage") == stage
            and (agent is None or r.meta.get("agent") == agent)]


def find_tests(state: RunState, **attrs: Any) -> list[Any]:
    out = []
    for t in state.tests:
        if all((t.input.args if k == "args" else getattr(t, k)) == v for k, v in attrs.items()):
            out.append(t)
    return out


def start_build(request: str, runs_dir: Path, fixtures: Path, interactive: bool = False,
                cfg: Optional[AppConfig] = None, agents: tuple[str, ...] = ("builder", "skeptic"),
                **interface: Any) -> tuple[Orchestrator, MockProvider]:
    from ava.build import new_build_state

    cfg = cfg or mock_config()
    store = RunStore.create(runs_dir, "build")
    state = new_build_state(store.run_id, request, cfg, list(agents),
                            {"mock": True, "unsafe_local": True, "non_interactive": not interactive}, fixtures,
                            **interface)
    provider = MockProvider(fixtures)
    return Orchestrator(state, store, cfg, {"mock": provider}, _runner, interactive=interactive), provider


def start_compete(task_dir: Path, runs_dir: Path, cfg: Optional[AppConfig] = None,
                  agents: tuple[str, ...] = ("builder", "skeptic", "optimizer"),
                  same_model: Optional[str] = None) -> tuple[Orchestrator, MockProvider]:
    from ava.compete import new_compete_state

    cfg = cfg or mock_config()
    spec = load_task(task_dir)
    store = RunStore.create(runs_dir, spec.task_id)
    state = new_compete_state(store.run_id, spec, task_dir, cfg, list(agents),
                              {"mock": True, "unsafe_local": True}, same_model=same_model)
    provider = MockProvider(task_dir / "mock")
    return Orchestrator(state, store, cfg, {"mock": provider}, _runner, interactive=False), provider
