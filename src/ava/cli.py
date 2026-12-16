"""Command-line interface: run, hunt, resume, clarify, show, list, bench.

Exit codes: 0 DONE, 1 DONE_WITH_FAILURES, 2 FAILED / refused / bad config, 3 AWAITING_CLARIFICATION,
4 BUDGET_EXHAUSTED, 130 CANCELLED (Ctrl-C).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape

from ava import findings as F
from ava.config import AppConfig, ConfigError, apply_mock, load_config, run_roles, validate_for_real_run
from ava.execution import REFUSAL, DockerUnavailable, Runner, docker_available, select_runner
from ava.execution.local_runner import WARNING
from ava.hunt import new_hunt_state
from ava.models import RunState, RunStateName as S
from ava.orchestrator import Orchestrator, new_state
from ava.providers import build_providers
from ava.providers.base import Provider
from ava.report import markdown, print_summary
from ava.store import RunStore, atomic_write, list_runs
from ava.target import TargetError, load_target, notes_source
from ava.tasks import TaskError, load_task

app = typer.Typer(help="agent-v-agent: adversarial multi-agent code generation.", no_args_is_help=True,
                  pretty_exceptions_enable=False)
console = Console()
EXIT = {S.DONE: 0, S.DONE_WITH_FAILURES: 1, S.FAILED: 2, S.AWAITING_CLARIFICATION: 3, S.BUDGET_EXHAUSTED: 4,
        S.CANCELLED: 130}


def _fail(msg: str, code: int = 2) -> None:
    console.print(f"[bold red]error:[/] {msg}")
    raise typer.Exit(code)


def _providers(cfg: AppConfig, roles: list[str], mock_dir: Path) -> dict[str, Provider]:
    # AVA_MOCK_LATENCY: test hook to slow mock replies (e.g. to kill a run mid-flight in tests)
    return build_providers(cfg, roles, mock_dir, float(os.environ.get("AVA_MOCK_LATENCY", "0")))


def _runner_factory(unsafe_local: bool):
    cache: dict[str, Runner] = {}

    async def get() -> Runner:
        if "r" not in cache:
            cache["r"] = await select_runner(unsafe_local)
        return cache["r"]

    return get


def _drive(state: RunState, store: RunStore, cfg: AppConfig) -> None:
    roles = list(state.mode.get("llm_roles") or run_roles(state.agents))
    mock_dir = Path(state.mode.get("mock_dir") or Path(state.task_dir) / "mock")
    unsafe = bool(state.mode.get("unsafe_local"))
    if unsafe:
        console.print(f"[bold red]{WARNING}[/]")
    else:
        ok, reason = asyncio.run(docker_available())
        if not ok:
            _fail(REFUSAL.format(reason=reason))
    orch = Orchestrator(state, store, cfg, _providers(cfg, roles, mock_dir), _runner_factory(unsafe),
                        interactive=not state.mode.get("non_interactive"),
                        log=lambda st, msg: console.print(f"[dim]\\[{st}][/] {msg}"))
    try:
        final = asyncio.run(orch.run())
    except KeyboardInterrupt:
        store.save_report(markdown(state))
        _hunt_outputs(state, store)
        console.print(f"\n[yellow]Cancelled. State saved; resume with:[/] ./ava resume {store.run_id}")
        raise typer.Exit(130)
    except DockerUnavailable as e:
        _fail(str(e))
    store.save_report(markdown(state))
    print_summary(state, console)
    if _hunt_outputs(state, store):
        _print_findings(state)
    if final == S.AWAITING_CLARIFICATION:
        _print_questions(state)
        console.print(f"\nAnswer with: ./ava clarify {store.run_id}   then: ./ava resume {store.run_id}")
    console.print(f"run folder: {store.root}")
    raise typer.Exit(EXIT.get(final, 2))


def _hunt_outputs(state: RunState, store: RunStore) -> bool:
    """Bug hunts: findings.json, repro_test.py and (if a repair was accepted) repaired.py + repair.diff.
    Written at every stop, so completed findings survive a cancel, a pause or an exhausted budget."""
    if state.mode.get("workflow") != "hunt":
        return False
    found = F.classify(state)
    repro = F.repro_source(state, found)  # sets Finding.repro to None where no runnable test exists
    atomic_write(store.root / "findings.json", F.to_json(state, found))
    atomic_write(store.root / "repro_test.py", repro)
    repaired = F.repair_diff(state)
    if repaired is not None:
        atomic_write(store.root / "repaired.py", repaired[0])
        atomic_write(store.root / "repair.diff", repaired[1])
    return True


def _print_findings(state: RunState) -> None:
    console.rule("Findings about your code")
    lines = F.summary_lines(F.classify(state))
    console.print(f"[bold]{escape(lines[0])}[/]")
    for line in lines[1:]:
        console.print(f"  {escape(line)}")
    console.print("details: findings.json, report.md; runnable counterexamples: repro_test.py")


def _print_questions(state: RunState) -> None:
    open_ids = state.mode.get("open_questions", [])
    console.rule("Questions for the task author (one batch)")
    for q in state.clarifications:
        if q.id in open_ids:
            console.print(f"[bold]{q.id}[/] ({q.kind}, affects {len(q.affects_test_ids)} test(s)): {q.question}")
            for i, o in enumerate(q.options, 1):
                console.print(f"    {i}. {o}")


def _config(mock: bool, budget: Optional[float]) -> AppConfig:
    try:
        cfg = load_config()
    except ConfigError as e:
        _fail(str(e))
    if mock:
        apply_mock(cfg)
    if budget is not None:
        cfg.max_cost_usd = budget
    return cfg


@app.command()
def run(task_dir: Path, mock: bool = typer.Option(False, "--mock", help="deterministic mock providers"),
        unsafe_local: bool = typer.Option(False, "--unsafe-local", help="run code WITHOUT a sandbox (dev only)"),
        non_interactive: bool = typer.Option(False, "--non-interactive", help="exclude ambiguous tests, never pause"),
        agents: Optional[str] = typer.Option(None, "--agents", help="comma list, e.g. builder,skeptic,optimizer"),
        budget: Optional[float] = typer.Option(None, "--budget", help="max cost in USD for this run")) -> None:
    """Start a new run on a task folder."""
    cfg = _config(mock, budget)
    try:
        spec = load_task(task_dir)
    except TaskError as e:
        _fail(str(e))
    names = [a.strip() for a in (agents.split(",") if agents else cfg.default_agents) if a.strip()]
    for n in names:
        if n not in cfg.agents:
            _fail(f"unknown agent '{n}' (configured: {', '.join(cfg.agents)})")
        cfg.agents[n].enabled = True
    if len(names) < 2:
        _fail("at least 2 agents are needed")
    try:
        validate_for_real_run(cfg, run_roles(names))
    except ConfigError as e:
        _fail(str(e))
    store = RunStore.create(cfg.runs_dir, spec.task_id)
    state = new_state(store.run_id, spec, task_dir.resolve(), cfg, names,
                      {"mock": mock, "unsafe_local": unsafe_local, "non_interactive": non_interactive,
                       "runner": "unsafe-local" if unsafe_local else "docker", "budget_usd": cfg.max_cost_usd})
    store.save_state(state)
    console.print(f"run {store.run_id} ({'mock' if mock else 'real'} providers, agents: {', '.join(names)})")
    _drive(state, store, cfg)


@app.command()
def hunt(file: Path = typer.Argument(..., help="Python file with the function to review"),
         function: Optional[str] = typer.Option(None, "--function", "-f", help="function name (needed if the file "
                                                "has several public functions)"),
         spec: list[Path] = typer.Option([], "--spec", help="extra requirements: a text/markdown file (repeatable); "
                                         "its >>> examples become trusted tests"),
         repair: bool = typer.Option(False, "--repair", help="also propose a fix (your file is never changed)"),
         mock: bool = typer.Option(False, "--mock", help="deterministic mock providers"),
         mock_dir: Optional[Path] = typer.Option(None, "--mock-dir", help="fixtures (default: <file dir>/mock)"),
         unsafe_local: bool = typer.Option(False, "--unsafe-local", help="run code WITHOUT a sandbox (dev only)"),
         non_interactive: bool = typer.Option(False, "--non-interactive", help="never pause; open questions are "
                                              "reported as ambiguities"),
         agents: Optional[str] = typer.Option(None, "--agents", help="comma list, e.g. builder,skeptic"),
         budget: Optional[float] = typer.Option(None, "--budget", help="max cost in USD for this run")) -> None:
    """Bug hunt: agents try to prove bugs in an existing function with tests run in the sandbox."""
    cfg = _config(mock, budget)
    try:
        target = load_target(file, function, [notes_source(p) for p in spec])
    except (TargetError, OSError, UnicodeDecodeError) as e:
        _fail(str(e))
    names = [a.strip() for a in (agents.split(",") if agents else cfg.default_agents) if a.strip()]
    for n in names:
        if n not in cfg.agents:
            _fail(f"unknown agent '{n}' (configured: {', '.join(cfg.agents)})")
        cfg.agents[n].enabled = True
    if not names:
        _fail("at least 1 agent is needed")
    roles = run_roles(names, synthesizer=repair)
    try:
        validate_for_real_run(cfg, roles)
    except ConfigError as e:
        _fail(str(e))
    fixtures = mock_dir or target.path.parent / "mock"
    if mock and not fixtures.is_dir():
        _fail(f"--mock replays recorded answers from {fixtures}, which does not exist. Mock mode only works for "
              "files with fixtures (try examples/bughunt/durations.py); drop --mock to use real models.")
    store = RunStore.create(cfg.runs_dir, target.spec.task_id)
    state = new_hunt_state(store.run_id, target, cfg, names, repair, {
        "mock": mock, "unsafe_local": unsafe_local, "non_interactive": non_interactive,
        "runner": "unsafe-local" if unsafe_local else "docker"}, fixtures)
    store.save_state(state)
    console.print(f"hunt {store.run_id}: {target.function}() in {target.path} "
                  f"({len(target.spec.trusted_tests)} docstring example(s) used as trusted tests)")
    for why in target.skipped_examples:
        console.print(f"[dim]  docstring example not used: {why}[/]")
    if not mock:
        sent = ", ".join(sorted({f"{cfg.role(r).provider} ({r})" for r in roles}))
        console.print(f"[yellow]The source of {target.path.name} and its docstring will be sent to: {sent}.[/]")
    _drive(state, store, cfg)


@app.command()
def repro(run_id: str,
          file: Optional[Path] = typer.Option(None, "--file", help="code to check (default: the hunted file as it "
                                              "is now on disk)"),
          repaired: bool = typer.Option(False, "--repaired", help="check the accepted repair instead"),
          unsafe_local: bool = typer.Option(False, "--unsafe-local", help="run WITHOUT a sandbox (dev only)")) -> None:
    """Re-run a hunt's findings in the sandbox, e.g. after you fixed your code. Exit 0 = all fixed."""
    from ava.hunt import reproduce

    store, state, cfg = _open(run_id)
    if state.mode.get("workflow") != "hunt":
        _fail("repro works on bug-hunt runs (ava hunt)")
    if repaired:
        best = state.best_candidate_id
        if not best or best == F.TARGET_ID:
            _fail("this run has no accepted repair")
        code, label = state.candidate(best).code, f"accepted repair {best}"
    else:
        path = Path(file or state.mode["target_file"])
        try:
            now = load_target(path, state.spec.function_name)  # same checks as a hunt (parses, stdlib only)
        except (TargetError, OSError, UnicodeDecodeError) as e:
            _fail(str(e))
        code, changed = now.source, now.sha256 != state.mode.get("target_sha256")
        label = f"{path}" + (" (changed since the hunt)" if changed else " (unchanged since the hunt)")
    if unsafe_local:
        console.print(f"[bold red]{WARNING}[/]")
    async def go() -> list:
        return await reproduce(state, code, await select_runner(unsafe_local), cfg)

    try:
        pairs = asyncio.run(go())
    except DockerUnavailable as e:
        _fail(str(e))
    if not pairs:
        console.print("this run has no bug or performance findings to reproduce")
        raise typer.Exit(0)
    console.rule(f"Reproducing the findings of {store.run_id}")
    console.print(f"code: {escape(label)}")
    still = 0
    for f, r in pairs:
        ok = r.status.value == "passed"
        still += not ok
        mark = "[green]fixed[/]" if ok else "[red]still fails[/]"
        console.print(f"{f.id} {mark}: {escape(f.call)} -> expected {escape(f.expected)}, "
                      f"now {escape(F.actual_text(r))}")
    console.print(f"{len(pairs) - still}/{len(pairs)} fixed (run in {'unsafe-local' if unsafe_local else 'docker'})")
    raise typer.Exit(1 if still else 0)


def _open(run_id: str) -> tuple[RunStore, RunState, AppConfig]:
    cfg = _config(False, None)
    try:
        store = RunStore.open(cfg.runs_dir, run_id)
    except FileNotFoundError as e:
        _fail(str(e))
    state = store.load_state()
    if state.mode.get("mock"):
        apply_mock(cfg)
    cfg.max_cost_usd = state.budget.max_cost_usd
    return store, state, cfg


@app.command()
def resume(run_id: str) -> None:
    """Resume a paused, cancelled or interrupted run from its state.json."""
    store, state, cfg = _open(run_id)
    if state.current_state in (S.DONE, S.DONE_WITH_FAILURES, S.FAILED, S.BUDGET_EXHAUSTED):
        _fail(f"run already finished ({state.current_state.value})", 2)
    _drive(state, store, cfg)


@app.command()
def clarify(run_id: str, answer: list[str] = typer.Option([], "--answer", help="non-interactive: q1=2 or q1=free text")
            ) -> None:
    """Answer the open clarification questions of a paused run."""
    store, state, _cfg = _open(run_id)
    open_ids = state.mode.get("open_questions", [])
    if state.current_state != S.AWAITING_CLARIFICATION or not open_ids:
        _fail("this run has no open questions")
    given = dict(a.split("=", 1) for a in answer if "=" in a)
    for q in state.clarifications:
        if q.id not in open_ids:
            continue
        raw = given.get(q.id)
        if raw is None:
            console.print(f"\n[bold]{q.id}[/]: {q.question}")
            for i, o in enumerate(q.options, 1):
                console.print(f"  {i}. {o}")
            raw = typer.prompt("answer (number or free text)")
        q.answer = q.options[int(raw) - 1] if raw.strip().isdigit() and 1 <= int(raw) <= len(q.options) else raw.strip()
        console.print(f"{q.id} -> {q.answer}")
    store.save_state(state)
    console.print(f"saved. Continue with: ./ava resume {store.run_id}")


@app.command()
def show(run_id: str, code: bool = typer.Option(True, "--code/--no-code")) -> None:
    """Show the report of a run."""
    store, state, _ = _open(run_id)
    print_summary(state, console, show_code=code)
    if state.mode.get("workflow") == "hunt":
        _print_findings(state)
    if state.current_state == S.AWAITING_CLARIFICATION:
        _print_questions(state)
    console.print(f"report: {store.root / 'report.md'}")


@app.command("list")
def list_cmd() -> None:
    """List runs, newest first."""
    cfg = _config(False, None)
    for p in list_runs(cfg.runs_dir):
        try:
            st = RunState.model_validate_json((p / "state.json").read_text())
            console.print(f"{p.name:45} {st.current_state.value:24} ${st.budget.usage_reported_usd:.4f} "
                          f"best={st.best_candidate_id}")
        except Exception as e:  # noqa: BLE001 - a corrupt run folder must not break listing
            console.print(f"{p.name:45} [red]unreadable: {e}[/]")


@app.command()
def bench(config: str = typer.Argument(..., help="B1-B4, C1-C4, B, C or all (comma list ok)"),
          tasks: int = typer.Option(30, "--tasks"), mock: bool = typer.Option(False, "--mock"),
          unsafe_local: bool = typer.Option(False, "--unsafe-local"), repeats: int = typer.Option(3, "--repeats"),
          dataset: Optional[Path] = typer.Option(None, "--dataset", help="HumanEval+ Mini .jsonl.gz"),
          confirm_spend: bool = typer.Option(False, "--confirm-spend", help="allow real API spending")) -> None:
    """Research benchmark: B1-B4, C1-C3 (+C4), B, C or all, over the first N HumanEval+ tasks."""
    from ava.bench.runner import bench_main

    raise typer.Exit(bench_main(config, tasks, mock, unsafe_local, repeats, dataset, console, confirm_spend))
