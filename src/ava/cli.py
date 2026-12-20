"""Command-line interface: build, run, hunt, repro, resume, clarify, show, list, bench.

Exit codes: 0 DONE, 1 DONE_WITH_FAILURES, 2 FAILED / refused / bad config, 3 AWAITING_CLARIFICATION,
4 BUDGET_EXHAUSTED, 130 CANCELLED (Ctrl-C).
"""

from __future__ import annotations

import ast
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
from ava.build import MAX_REQUEST_CHARS, BuildError, new_build_state, spec_from_request
from ava.compete import apply_model_overrides, history_markdown, new_compete_state
from ava.hunt import new_hunt_state
from ava.models import RunState, RunStateName as S, TaskSpec
from ava.stages import FatalRunError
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
    _build_outputs(state, store, final)
    if state.mode.get("workflow") == "compete":
        console.rule("Competition")
        console.print(escape(state.final_message or ""))
        console.print(f"round by round (versions, attacks, failures, revisions): ./ava history {store.run_id} [--code]")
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


def _build_outputs(state: RunState, store: RunStore, final: S) -> None:
    """Builds: the best code goes to solution.py in the run folder; into your project (--output) only when every
    mandatory test passed, and never over a file that was not there when the build started (unless --force)."""
    if not state.mode.get("build") or not state.best_candidate_id:
        return
    code = state.candidate(state.best_candidate_id).code
    atomic_write(store.root / "solution.py", code)
    console.rule("Result")
    console.print(f"code: {store.root / 'solution.py'} ({state.best_candidate_id})")
    out = state.mode.get("output_file")
    if not out:
        return
    out = Path(out)
    if final != S.DONE:
        console.print(f"[yellow]{out} was not written: the code did not pass every mandatory test "
                      f"(see report.md). Copy solution.py yourself if you want it anyway.[/]")
    elif out.exists() and not state.mode.get("force") and not state.mode.get("output_existed"):
        console.print(f"[yellow]{out} was created by something else during the build; not overwritten. "
                      f"The code is in solution.py.[/]")
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(out, code)
        console.print(f"[green]written to {out}[/]")


def _agent_names(cfg: AppConfig, agents: Optional[str], minimum: int) -> list[str]:
    names = [a.strip() for a in (agents.split(",") if agents else cfg.default_agents) if a.strip()]
    for n in names:
        if n not in cfg.agents:
            _fail(f"unknown agent '{n}' (configured: {', '.join(cfg.agents)})")
        cfg.agents[n].enabled = True
    if len(names) < minimum:
        _fail(f"at least {minimum} agent{'s are' if minimum > 1 else ' is'} needed")
    return names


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
    names = _agent_names(cfg, agents, 2)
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
def compete(task_dir: Optional[Path] = typer.Argument(None, help="task folder with task.toml (or use --request)"),
            request: Optional[str] = typer.Option(None, "--request", help="the requirements in plain words "
                                                  "(instead of a task folder; >>> examples become trusted tests)"),
            request_file: Optional[Path] = typer.Option(None, "--request-file", help="read --request from a file"),
            signature: Optional[str] = typer.Option(None, "--signature", help="with --request: the exact header, "
                                                    "e.g. 'def f(s: str) -> int'"),
            rounds: Optional[int] = typer.Option(None, "--rounds", help="attack rounds (default: ava.toml)"),
            patience: Optional[int] = typer.Option(None, "--patience", help="stop after N revision phases "
                                                   "that fixed nothing"),
            regression_policy: Optional[str] = typer.Option(None, "--regression-policy", help="reject | accept: "
                                                            "may a revision break a test its parent passed?"),
            same_model: Optional[str] = typer.Option(None, "--same-model", help="homogeneous competition: every "
                                                     "agent uses this provider:model independently"),
            agents: Optional[str] = typer.Option(None, "--agents", help="comma list, e.g. builder,skeptic,optimizer"),
            budget: Optional[float] = typer.Option(None, "--budget", help="max cost in USD for the whole competition"),
            mock: bool = typer.Option(False, "--mock", help="deterministic mock providers (free)"),
            mock_dir: Optional[Path] = typer.Option(None, "--mock-dir", help="fixtures (default: <task>/mock)"),
            unsafe_local: bool = typer.Option(False, "--unsafe-local", help="run code WITHOUT a sandbox (dev only)"),
            ) -> None:
    """Iterative competition: agents write code, attack each other's current versions, revise their own."""
    cfg = _config(mock, budget)
    comp = cfg.competition
    if rounds is not None:
        comp.max_rounds = rounds
    if patience is not None:
        comp.patience = patience
    if regression_policy is not None:
        if regression_policy not in ("reject", "accept"):
            _fail("--regression-policy must be 'reject' or 'accept'")
        comp.regression_policy = regression_policy  # type: ignore[assignment]
    if not 1 <= comp.max_rounds <= 10 or not 1 <= comp.patience <= 10:
        _fail("--rounds and --patience must be between 1 and 10")
    if mock and same_model and not same_model.startswith("mock:"):
        _fail("--mock never calls a real model; use --same-model mock:mock (or drop --mock)")
    spec, task_dir = _compete_spec(task_dir, request, request_file, signature)
    names = _agent_names(cfg, agents, 2)
    store = RunStore.create(cfg.runs_dir, spec.task_id)
    try:
        state = new_compete_state(store.run_id, spec, task_dir.resolve(), cfg, names,
                                  {"mock": mock, "unsafe_local": unsafe_local,
                                   "runner": "unsafe-local" if unsafe_local else "docker",
                                   "budget_usd": cfg.max_cost_usd,
                                   **({"mock_dir": str(mock_dir.resolve())} if mock_dir else {})},
                                  same_model=same_model)
        validate_for_real_run(cfg, run_roles(names, synthesizer=False))
    except (ConfigError, FatalRunError) as e:
        _fail(str(e))
    store.save_state(state)
    c = state.mode["competition"]
    console.print(f"competition {store.run_id} ({'mock' if mock else 'real'} providers, {c['kind']}: "
                  + ", ".join(f"{a}={m}" for a, m in c["models"].items()) + f"; up to {comp.max_rounds} rounds, "
                  f"regression policy {comp.regression_policy}, at most ${cfg.max_cost_usd:.2f} in total)")
    _drive(state, store, cfg)


def _compete_spec(task_dir: Optional[Path], request: Optional[str], request_file: Optional[Path],
                  signature: Optional[str]) -> tuple[TaskSpec, Path]:
    """A competition's spec: a task folder, or a plain request with the function's exact signature (the request is
    the specification, verbatim, as in ``ava build``; no interface draft call)."""
    if request_file is not None:
        if request is not None:
            _fail("give --request or --request-file, not both")
        try:
            request = request_file.read_text()
        except (OSError, UnicodeDecodeError) as e:
            _fail(str(e))
    if (task_dir is None) == (request is None):
        _fail("give either a task folder or --request with --signature")
    if task_dir is not None:
        if signature:
            _fail("--signature only goes with --request")
        try:
            return load_task(task_dir), task_dir
        except TaskError as e:
            _fail(str(e))
    if not signature:
        _fail("--request needs --signature, e.g. --signature 'def parse(s: str) -> int'")
    try:
        name = ast.parse(signature.strip().rstrip(":") + ":\n    pass\n").body[0].name  # type: ignore[attr-defined]
        spec, _skipped = spec_from_request(request.strip(), name, signature)  # type: ignore[union-attr]
    except (SyntaxError, IndexError, AttributeError, BuildError) as e:
        _fail(f"unusable --signature {signature!r}: {e}")
    if not spec.description.strip() or len(request or "") > MAX_REQUEST_CHARS:  # type: ignore[union-attr]
        _fail(f"the request must be non-empty and at most {MAX_REQUEST_CHARS} characters")
    return spec, Path.cwd()


@app.command()
def ask(request: Optional[str] = typer.Argument(None, help="the request, in plain words"),
        request_file: Optional[Path] = typer.Option(None, "--from", "-r", help="read the request from a file"),
        context_file: list[Path] = typer.Option([], "--context-file", "-c", help="text given to every model with "
                                                "the request (code, files, notes); repeatable"),
        agents: Optional[str] = typer.Option(None, "--agents", help="comma list of models (agents in ava.toml)"),
        rounds: int = typer.Option(1, "--rounds", help="critique-and-revise rounds (0-3)"),
        budget: Optional[float] = typer.Option(None, "--budget", help="max cost in USD for the whole answer"),
        estimate: bool = typer.Option(False, "--estimate", help="print the most it can cost, make no calls"),
        mock: bool = typer.Option(False, "--mock", help="deterministic mock providers (free)"),
        mock_dir: Optional[Path] = typer.Option(None, "--mock-dir", help="fixtures for --mock"),
        ) -> None:
    """Multi-model answer: independent answers, anonymous cross-critique, self-revision, synthesis by a judge.
    For requests that cannot be verified by running code (nothing is executed)."""
    from ava.ask import AskError, AskRun, answer_markdown, new_ask_state, worst_case_usd

    if (request is None) == (request_file is None):
        _fail("give the request either as text or with --from FILE (not both)")
    try:
        text = request if request is not None else request_file.read_text()  # type: ignore[union-attr]
        context = "\n\n".join(f"### {p}\n{p.read_text()}" for p in context_file)
    except (OSError, UnicodeDecodeError) as e:
        _fail(str(e))
    cfg = _config(mock, budget)
    names = _agent_names(cfg, agents, 2)
    try:
        worst = worst_case_usd(cfg, names, rounds, text, context)
    except AskError as e:
        _fail(str(e))
    if estimate:
        console.print(f"at most ${worst:.4f} in total if every call uses its whole output limit (no retries); "
                      f"budget ${cfg.max_cost_usd:.2f}. No calls made.")
        raise typer.Exit(0)
    if not mock:
        try:
            validate_for_real_run(cfg, run_roles(names, synthesizer=False))
        except ConfigError as e:
            _fail(str(e))
    elif not (mock_dir and mock_dir.is_dir()):
        _fail("--mock replays recorded answers and needs --mock-dir with fixtures (try --mock-dir "
              "examples/ask_demo/mock)")
    store = RunStore.create(cfg.runs_dir, "ask")
    try:
        state = new_ask_state(store.run_id, text, context, cfg, names, rounds,
                              {"mock": mock, "worst_case_usd": round(worst, 6)})
    except AskError as e:
        _fail(str(e))
    roles = run_roles(names, synthesizer=False)
    providers = _providers(cfg, roles, mock_dir or Path.cwd())
    runner = AskRun(state, store, cfg, providers, log=lambda msg: console.print(f"[dim]\\[ask][/] {escape(msg)}"))
    runner.save()
    console.print(f"ask {store.run_id} ({'mock' if mock else 'real'} providers: "
                  + ", ".join(f"{a}={m}" for a, m in state["models"].items())
                  + f"; {rounds} critique round(s), at most ${cfg.max_cost_usd:.2f} in total)")

    async def go() -> str:
        if not mock:  # one tiny call per model first: a broken key fails before any real spend
            await asyncio.gather(*(runner.llm.validate_model(r) for r in dict.fromkeys(roles)))
        return await runner.run()

    try:
        status = asyncio.run(go())
    except KeyboardInterrupt:
        state["status"], state["phase"] = "cancelled", "cancelled"
        runner.save()
        atomic_write(store.root / "answer.md", answer_markdown(state))
        console.print(f"\n[yellow]Cancelled. Partial results: {store.root / 'answer.md'}[/]")
        raise typer.Exit(130)
    except ConfigError as e:
        state["status"], state["phase"] = "failed", "finished"
        state["incomplete"].append(str(e))
        runner.save()
        _fail(str(e))
    console.rule("Answer")
    console.print(escape((store.root / "answer.md").read_text()))
    console.print(f"run folder: {store.root}")
    raise typer.Exit({"done": 0, "done_with_failures": 1, "budget_stopped": 4}.get(status, 2))


@app.command()
def history(run_id: str, code: bool = typer.Option(False, "--code", help="include every code version and the "
                                                    "diff of each revision")) -> None:
    """Show a competition round by round: versions, attacks, verified failures, revisions, the winner and why."""
    store, state, _ = _open(run_id)
    lines = history_markdown(state, code=code)
    if not lines:
        _fail("this run is not a competition (start one with `ava compete`)")
    from rich.markdown import Markdown
    console.print(Markdown("\n".join(lines)))
    atomic_write(store.root / "history.md", "\n".join(lines) + "\n")
    console.print(f"saved: {store.root / 'history.md'}")


@app.command()
def build(request: Optional[str] = typer.Argument(None, help="what to build, in plain words"),
          request_file: Optional[Path] = typer.Option(None, "--from", "-r", help="read the request from a file "
                                                      "(text/markdown; >>> examples become trusted tests)"),
          output: Optional[Path] = typer.Option(None, "--output", "-o", help="write the finished code here "
                                                "(only if it passes every mandatory test)"),
          force: bool = typer.Option(False, "--force", help="allow --output to replace an existing file"),
          function: Optional[str] = typer.Option(None, "--function", "-f", help="function name to use"),
          signature: Optional[str] = typer.Option(None, "--signature", help="exact header, e.g. "
                                                  "'def f(s: str) -> int' (skips the interface draft)"),
          mock: bool = typer.Option(False, "--mock", help="deterministic mock providers"),
          mock_dir: Optional[Path] = typer.Option(None, "--mock-dir", help="fixtures for --mock"),
          unsafe_local: bool = typer.Option(False, "--unsafe-local", help="run code WITHOUT a sandbox (dev only)"),
          non_interactive: bool = typer.Option(False, "--non-interactive", help="exclude ambiguous tests, never pause"),
          agents: Optional[str] = typer.Option(None, "--agents", help="comma list, e.g. builder,skeptic,optimizer"),
          budget: Optional[float] = typer.Option(None, "--budget", help="max cost in USD for this run")) -> None:
    """Build a function from a plain request: agents compete, attack each other's code, and the tests run in the
    sandbox. Unclear points become questions for you."""
    if (request is None) == (request_file is None):
        _fail("give the request either as text or with --from FILE (not both)")
    try:
        text = request if request is not None else request_file.read_text()  # type: ignore[union-attr]
    except (OSError, UnicodeDecodeError) as e:
        _fail(str(e))
    if output is not None and output.exists() and not force:
        _fail(f"{output} already exists; use --force to replace it, or choose another --output")
    if output is not None and output.suffix != ".py":
        _fail("--output must be a .py file")
    cfg = _config(mock, budget)
    names = _agent_names(cfg, agents, 2)
    try:
        validate_for_real_run(cfg, run_roles(names))
    except ConfigError as e:
        _fail(str(e))
    if mock and not (mock_dir and mock_dir.is_dir()):
        _fail("--mock replays recorded answers and needs --mock-dir with fixtures (try --from "
              "examples/plain_request/request.md --mock-dir examples/parse_duration/mock); drop --mock to use real models.")
    store = RunStore.create(cfg.runs_dir, "build")
    try:
        state = new_build_state(store.run_id, text, cfg, names, {
            "mock": mock, "unsafe_local": unsafe_local, "non_interactive": non_interactive, "force": force,
            "output_existed": bool(output and output.exists()),
            "runner": "unsafe-local" if unsafe_local else "docker"}, mock_dir or Path.cwd() / "mock",
            function=function, signature=signature, output=output)
    except BuildError as e:
        _fail(str(e))
    store.save_state(state)
    console.print(f"build {store.run_id} ({'mock' if mock else 'real'} providers, agents: {', '.join(names)})")
    if state.mode["interface_drafted"]:
        console.print(f"interface: {state.spec.signature}")
    for why in state.mode["skipped_examples"]:
        console.print(f"[dim]  example not used: {why}[/]")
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
    names = _agent_names(cfg, agents, 1)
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
    apply_model_overrides(cfg, state.mode)  # competitions: the models (and equal max_tokens) they started with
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
          confirm_spend: bool = typer.Option(False, "--confirm-spend", help="allow real API spending"),
          budget: Optional[float] = typer.Option(None, "--budget", help="cap per run in USD (default: ava.toml)"),
          max_total: Optional[float] = typer.Option(None, "--max-total", help="hard limit in USD for the whole "
                                                    "benchmark: a run starts only if its cap still fits")) -> None:
    """Research benchmark: B1-B4, C1-C3 (+C4), B, C or all, over the first N HumanEval+ tasks."""
    from ava.bench.runner import bench_main

    raise typer.Exit(bench_main(config, tasks, mock, unsafe_local, repeats, dataset, console, confirm_spend,
                                budget, max_total))
