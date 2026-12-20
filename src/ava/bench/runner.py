"""`ava bench <config> --tasks N`: run configurations over a held-out task subset, score, index, summarize.

Order per configuration: run to a FINAL state -> only then held-out scoring and test labelling.
C4 runs first; C1-C3 then get a token target equal to C4's measured average per run.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import time
from datetime import datetime
from pathlib import Path
from statistics import mean
from typing import Any, Optional

from rich.console import Console

from ava.bench import heldout
from ava.bench.configs import TOKEN_TOLERANCE, BenchConfig, parse
from ava.bench.heldout import scorer
from ava.bench.index import build
from ava.bench.summary import write as write_summary
from ava.config import AppConfig, ConfigError, apply_mock, load_config, validate_for_real_run
from ava.execution import REFUSAL, ExecLimits, Runner, docker_available, select_runner
from ava.models import FINAL_STATES, RunState
from ava.orchestrator import Orchestrator, new_state
from ava.providers import build_providers
from ava.providers.base import Provider
from ava.report import markdown
from ava.store import RunStore

REPO = Path(__file__).resolve().parents[3]
MOCK_DIR = REPO / "bench" / "mock"


def results_root() -> Path:
    return Path(os.environ.get("AVA_BENCH_DIR", REPO / "bench" / "results"))


def _providers(cfg: AppConfig, agents: list[str], task_mock_dir: Path) -> dict[str, Provider]:
    """Only for the models that run: another configured model may have no API key."""
    return build_providers(cfg, [*agents, "adjudicator", "synthesizer"], task_mock_dir)


def _run_cfg(base: AppConfig, conf: BenchConfig, target: Optional[int]) -> AppConfig:
    cfg = copy.deepcopy(base)
    for a in conf.agents:
        cfg.agents[a].enabled = True
    if target:
        # hard cap: the +15% tolerance plus one worst-case reservation, so a reservation near the end of
        # the loop is not refused before the (actual-usage based) stopping rule applies
        biggest = max(r.max_tokens for r in [*cfg.agents.values(), cfg.adjudicator, cfg.synthesizer])
        cfg.max_total_tokens = int(target * (1 + TOKEN_TOLERANCE)) + 2 * biggest
    return cfg


async def run_one(base: AppConfig, conf: BenchConfig, task: heldout.HiddenTask, rep_dir: Path, mock: bool,
                  get_runner: Any, target: Optional[int]) -> dict[str, Any]:
    spec = heldout.public_task(task)
    cfg = _run_cfg(base, conf, target)
    store = RunStore.create(rep_dir, spec.task_id)
    mock_dir = MOCK_DIR / spec.task_id
    if mock and not mock_dir.is_dir():
        raise ConfigError(f"no mock fixtures for {task.task_id} in {mock_dir} (only the proof tasks have them)")
    mode = {"workflow": conf.workflow, "bench_config": conf.name, "mock": mock, "non_interactive": True,
            "unsafe_local": get_runner.unsafe, "token_target": target}
    state = new_state(store.run_id, spec, mock_dir if mock else store.root, cfg, list(conf.agents), mode)
    orch = Orchestrator(state, store, cfg, _providers(cfg, list(conf.agents), mock_dir), get_runner, interactive=False)
    t0 = time.monotonic()
    await orch.run()
    latency = time.monotonic() - t0
    store.save_report(markdown(state))
    assert state.current_state in FINAL_STATES, state.current_state  # held-out scoring needs a final state
    runner: Runner = await get_runner()
    limits = ExecLimits.for_spec(spec, timeout_ms=cfg.timeout_ms, mem_mb=cfg.mem_mb,
                                 recursion_limit=cfg.recursion_limit)
    score = await scorer.score(runner, task, state, limits)
    labels = await scorer.label_generated_tests(runner, task, state, limits)
    out = {"task_id": task.task_id, "config": conf.name, "final_state": state.current_state.value,
           "best_candidate": state.best_candidate_id, "pass_all": score.pass_all, "pass_rate": score.pass_rate,
           "hidden_total": score.hidden_total, "usable_hidden": score.usable_hidden, "failures": score.failures,
           "labels": [vars(x) for x in labels], "latency_s": latency,
           "tokens": state.budget.tokens_in + state.budget.tokens_out,
           "cost_usd": state.budget.usage_reported_usd}
    (store.root / "heldout.json").write_text(json.dumps(out, indent=1))
    return out


def _runner_factory(unsafe: bool) -> Any:
    cache: dict[str, Runner] = {}

    async def get() -> Runner:
        if "r" not in cache:
            cache["r"] = await select_runner(unsafe)
        return cache["r"]

    get.unsafe = unsafe  # type: ignore[attr-defined]
    return get


def may_start(spent_usd: float, run_cap_usd: float, max_total_usd: Optional[float]) -> bool:
    """Hard total limit: a run starts only if, even at its own cap, the benchmark stays within the total.
    Runs are sequential and each run's spend (settled + outstanding reservations) never exceeds its cap, so
    the total cannot exceed ``max_total_usd`` (in price-table terms; the real bill may differ slightly)."""
    return max_total_usd is None or spent_usd + run_cap_usd <= max_total_usd + 1e-9


async def bench_async(configs: list[BenchConfig], tasks: list[heldout.HiddenTask], base: AppConfig, mock: bool,
                      unsafe: bool, repeats: int, bench_dir: Path, console: Console,
                      max_total_usd: Optional[float] = None) -> Path:
    get_runner = _runner_factory(unsafe)
    c4_tokens: list[int] = []
    spent, skipped = 0.0, 0
    for conf in configs:
        target = None
        if conf.budget_controlled and conf.name != "C4":
            target = int(mean(c4_tokens)) if c4_tokens else None
            if not target:
                raise ConfigError("C4 produced no token measurement; cannot set the C1-C3 budget")
        for rep in range(1, repeats + 1):
            rep_dir = bench_dir / "runs" / conf.name / f"rep{rep}"
            for task in tasks:
                if not may_start(spent, base.max_cost_usd, max_total_usd):
                    skipped += 1
                    continue
                r = await run_one(base, conf, task, rep_dir, mock, get_runner, target)
                spent += r["cost_usd"]
                if conf.name == "C4":
                    c4_tokens.append(r["tokens"])
                console.print(f"{conf.name} rep{rep} {task.task_id}: {r['final_state']} best={r['best_candidate']} "
                              f"held-out {r['pass_rate']:.2f} {'PASS' if r['pass_all'] else 'fail'} "
                              f"tokens={r['tokens']} cost=${r['cost_usd']:.4f} (total ${spent:.4f})")
    db = build(bench_dir)
    meta = {"timestamp": bench_dir.name, "mock": mock, "dataset": heldout.DATASET_FILE, "repeats": repeats,
            "tasks": [t.task_id for t in tasks], "runner": "unsafe-local" if unsafe else "docker",
            "spent_usd": spent, "max_total_usd": max_total_usd, "skipped_runs": skipped,
            "models": {r: f"{base.role(r).provider}:{base.role(r).model}"
                       for r in sorted({a for c in configs for a in c.agents}) + ["adjudicator", "synthesizer"]}}
    if skipped:
        console.print(f"[yellow]{skipped} run(s) not started: the total limit ${max_total_usd:.2f} was reached[/]")
    console.print(f"total spent (usage-reported): ${spent:.4f}")
    return write_summary(bench_dir, db, meta)


def bench_main(config: str, n_tasks: int, mock: bool, unsafe_local: bool, repeats: int,
               dataset: Optional[Path], console: Console, confirm_spend: bool = False,
               run_cap_usd: Optional[float] = None, max_total_usd: Optional[float] = None) -> int:
    if max_total_usd is not None and max_total_usd <= 0:
        console.print("[bold red]error:[/] --max-total must be > 0")
        return 2
    try:
        configs = parse(config)
        tasks = heldout.select(heldout.load(dataset), n_tasks)
        base = load_config()
        if run_cap_usd is not None:
            if run_cap_usd <= 0:
                raise ConfigError("--budget must be > 0")
            base.max_cost_usd = run_cap_usd
        if max_total_usd is not None and base.max_cost_usd > max_total_usd:
            raise ConfigError(f"the per-run cap ${base.max_cost_usd:.2f} is above --max-total "
                              f"${max_total_usd:.2f}: not even one run could start")
        if mock:
            apply_mock(base)
        configs = [c.with_agents(base.default_agents) for c in configs]
        need = max(base.role(a).max_tokens * base.prices[base.role(a).model].output_per_mtok / 1e6
                   for a in {a for c in configs for a in c.agents} | {"adjudicator", "synthesizer"}
                   if base.role(a).model in base.prices)
        if base.max_cost_usd < need:
            raise ConfigError(f"the per-run cap ${base.max_cost_usd:.2f} is below the most one call can cost "
                              f"(${need:.2f} at its max_tokens), so no run could do anything; raise --budget")
        if not mock:
            roles = sorted({a for c in configs for a in c.agents} | {"adjudicator", "synthesizer"})
            for a in roles:
                if a in base.agents:
                    base.agents[a].enabled = True
            validate_for_real_run(base, roles)
            runs = len(configs) * repeats * len(tasks)
            worst = runs * base.max_cost_usd if max_total_usd is None else min(runs * base.max_cost_usd,
                                                                                 max_total_usd)
            if not confirm_spend:
                console.print(f"[bold red]refusing to spend real money without --confirm-spend[/]: {runs} runs, "
                              f"each capped at ${base.max_cost_usd:.2f}; at most ${worst:.2f} in total"
                              + ("" if max_total_usd is not None else " (set a hard total with --max-total)") + ".")
                return 2
            console.print(f"real API: {runs} runs, at most ${worst:.2f} in total")
    except (ValueError, ConfigError, heldout.DatasetMissing) as e:
        console.print(f"[bold red]error:[/] {e}")
        return 2
    if unsafe_local:
        from ava.execution.local_runner import WARNING

        console.print(f"[bold red]{WARNING}[/]")
    else:
        ok, reason = asyncio.run(docker_available())
        if not ok:
            console.print(f"[bold red]error:[/] {REFUSAL.format(reason=reason)}")
            return 2
    bench_dir = results_root() / datetime.now().strftime("%Y%m%d-%H%M%S")
    bench_dir.mkdir(parents=True, exist_ok=True)
    try:
        out = asyncio.run(bench_async(configs, tasks, base, mock, unsafe_local, repeats, bench_dir, console,
                                      max_total_usd))
    except ConfigError as e:
        console.print(f"[bold red]error:[/] {e}")
        return 2
    console.print(f"summary: {out}")
    return 0


def load_state(run_dir: Path) -> RunState:
    return RunState.model_validate_json((run_dir / "state.json").read_text())
