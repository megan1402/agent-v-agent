"""Phase 6: benchmark workflows, held-out isolation, scoring, metrics, SQLite index, bench CLI."""

from __future__ import annotations

import ast
import asyncio
import gzip
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ava.bench import heldout
from ava.bench.configs import parse
from ava.bench.heldout import scorer
from ava.bench.index import build
from ava.bench.metrics import bootstrap_ci, precision_recall
from ava.execution import ExecLimits, LocalRunner
from ava.models import RunStateName
from ava.orchestrator import Orchestrator, new_state
from ava.providers.mock import MockProvider
from ava.store import RunStore

from helpers import ROOT, cli, mock_config

SRC = ROOT / "src" / "ava"
MOCK = ROOT / "bench" / "mock"

# A synthetic dataset in the EvalPlus record format (own prompts/references; same ids as the mock fixtures).
SYNTH = [
    {"task_id": "HumanEval/0", "entry_point": "has_close_elements",
     "prompt": 'from typing import List\n\n\ndef has_close_elements(numbers: List[float], threshold: float) -> bool:\n'
               '    """True if any two numbers are closer than threshold.\n'
               '    >>> has_close_elements([1.0, 2.0, 3.0], 0.5)\n    False\n'
               '    >>> has_close_elements([1.0, 2.8, 3.0, 4.0, 5.0, 2.0], 0.3)\n    True\n    """\n',
     "canonical_solution": "    s = sorted(numbers)\n    return any(b - a < threshold for a, b in zip(s, s[1:]))\n",
     "base_input": [[[1.0, 2.0, 3.0], 0.5], [[1.0, 5.0, 1.05], 0.1]],
     "plus_input": [[[9.0, 1.0, 9.01], 0.05], [[], 1.0]], "atol": 0},
    {"task_id": "HumanEval/1", "entry_point": "separate_paren_groups",
     "prompt": 'from typing import List\n\n\ndef separate_paren_groups(paren_string: str) -> List[str]:\n'
               '    """Split balanced groups, ignoring spaces.\n'
               "    >>> separate_paren_groups('( ) (( )) (( )( ))')\n    ['()', '(())', '(()())']\n"
               '    """\n',
     "canonical_solution": "    out, cur, d = [], '', 0\n    for c in paren_string.replace(' ', ''):\n"
                           "        cur += c\n        d += 1 if c == '(' else -1\n        if d == 0:\n"
                           "            out.append(cur)\n            cur = ''\n    return out\n",
     "base_input": [["(()) ()"], ["( )"]], "plus_input": [["((()))(())"]], "atol": 0},
    {"task_id": "HumanEval/2", "entry_point": "truncate_number",
     "prompt": 'def truncate_number(number: float) -> float:\n    """Decimal part of a positive number.\n'
               '    >>> truncate_number(3.5)\n    0.5\n    """\n',
     "canonical_solution": "    return number - int(number)\n",
     "contract": "    assert number > 0, 'invalid inputs'\n",
     "base_input": [[3.5], [1.25]], "plus_input": [[123.456], [0.001]], "atol": 0},
]


@pytest.fixture(scope="module")
def dataset(tmp_path_factory) -> Path:
    p = tmp_path_factory.mktemp("ds") / "synth.jsonl.gz"
    with gzip.open(p, "wt") as f:
        for r in SYNTH:
            f.write(json.dumps(r) + "\n")
    return p


# --------------------------------------------------------------------------- isolation


def _imports(path: Path) -> set[str]:
    mods = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            mods |= {f"{node.module}.{a.name}" for a in node.names}
    return mods


def test_import_boundary_static() -> None:
    guarded = [*(SRC / "agents").rglob("*.py"), *(SRC / "providers").rglob("*.py"), SRC / "adjudication.py",
               SRC / "synthesis.py", SRC / "orchestrator.py", SRC / "stages.py", SRC / "stages_loop.py",
               SRC / "workflows.py", SRC / "llm.py", SRC / "evaluation.py", *(SRC / "execution").rglob("*.py")]
    for f in guarded:
        bad = {m for m in _imports(f) if m.startswith(("ava.bench", "bench"))}
        assert not bad, f"{f} imports {bad}"
    # nothing outside ava/bench imports the held-out package directly
    for f in SRC.rglob("*.py"):
        if "bench" not in f.relative_to(SRC).parts:
            assert not {m for m in _imports(f) if "heldout" in m}, f


def test_import_boundary_runtime() -> None:
    code = ("import sys, ava.orchestrator, ava.cli, ava.adjudication, ava.synthesis;"
            "print([m for m in sys.modules if m.startswith('ava.bench')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_only_heldout_opens_the_dataset() -> None:
    for f in SRC.rglob("*.py"):
        text = f.read_text()
        if f.parent.name != "heldout":
            assert "gzip" not in text and "canonical_solution" not in text and "plus_input" not in text, f


def test_public_task_exposes_no_hidden_data(dataset: Path) -> None:
    for task in heldout.load(dataset).values():
        spec = heldout.public_task(task)
        spec_json = spec.model_dump_json()
        ref_first_line = task.reference[len(task.prompt):].strip().splitlines()[0]
        assert ref_first_line not in spec_json  # the reference solution never reaches the agents
        examples = [args for args, _ in heldout.doctest_examples(task.prompt, task.entry_point)]
        assert [t.input.args for t in spec.trusted_tests] == examples  # only the public docstring examples


def test_doctest_examples_parse() -> None:
    assert heldout.doctest_examples(SYNTH[0]["prompt"], "has_close_elements") == [
        ([[1.0, 2.0, 3.0], 0.5], False), ([[1.0, 2.8, 3.0, 4.0, 5.0, 2.0], 0.3], True)]
    assert heldout.doctest_examples(">>> f(x)\n1\n>>> f(2)\n", "f") == []  # non-literal / no result line


def test_missing_dataset_message(tmp_path: Path) -> None:
    with pytest.raises(heldout.DatasetMissing, match="curl -L -o bench/data/"):
        heldout.load(tmp_path / "nope.jsonl.gz")


# --------------------------------------------------------------------------- configs & workflows


def test_config_parsing() -> None:
    assert [c.name for c in parse("C2")] == ["C4", "C2"]  # C4 first: it sets the budget
    assert [c.name for c in parse("all")][0] == "C4" and len(parse("all")) == 8
    assert [c.name for c in parse("B1,B3")] == ["B1", "B3"]
    with pytest.raises(ValueError):
        parse("B9")


def _run(dataset: Path, tmp: Path, workflow: str, agents: tuple[str, ...], task_id: str = "HumanEval/0",
         target: int | None = None):
    task = heldout.load(dataset)[task_id]
    spec = heldout.public_task(task)
    cfg = mock_config()
    store = RunStore.create(tmp, spec.task_id)
    state = new_state(store.run_id, spec, MOCK / spec.task_id, cfg, list(agents),
                      {"workflow": workflow, "non_interactive": True, "token_target": target})
    provider = MockProvider(MOCK / spec.task_id)

    async def runner() -> LocalRunner:
        return LocalRunner()

    orch = Orchestrator(state, store, cfg, {"mock": provider}, runner, interactive=False)
    asyncio.run(orch.run())
    return orch, provider, task


def test_b1_is_exactly_one_attempt(dataset: Path, tmp_path: Path) -> None:
    orch, provider, _ = _run(dataset, tmp_path, "single", ("builder",))
    assert [r.meta["stage"] for r in provider.requests] == ["solve"]
    assert [c.id for c in orch.state.candidates] == ["builder-r0"]
    assert orch.state.current_state == RunStateName.DONE  # passes its docstring examples, still wrong (seeded)


def test_b2_self_repair_is_bounded_and_uses_own_tests_only(dataset: Path, tmp_path: Path) -> None:
    orch, provider, _ = _run(dataset, tmp_path, "self_repair", ("builder",))
    stages = [r.meta["stage"] for r in provider.requests]
    assert stages.count("solve") == 1 and stages.count("repair_candidate") <= orch.cfg.max_repair_iterations
    assert not {"adjudicate", "attack", "synthesize", "crosscheck"} & set(stages)
    assert {t.trust.value for t in orch.state.tests} <= {"self_accepted", "deterministic"}
    assert orch.state.best_candidate_id == "builder-fix1"


def test_b3_selects_without_attacking(dataset: Path, tmp_path: Path) -> None:
    orch, provider, _ = _run(dataset, tmp_path, "multi_select", ("builder", "skeptic"))
    stages = [r.meta["stage"] for r in provider.requests]
    assert stages.count("solve") == 2 and "attack" not in stages and "repair_candidate" not in stages
    assert orch.state.best_candidate_id == "skeptic-r0"


def test_budgeted_sampling_stops_near_the_token_target(dataset: Path, tmp_path: Path) -> None:
    orch, _, _ = _run(dataset, tmp_path, "sample", ("builder",), target=6000)
    used = orch.state.budget.tokens_in + orch.state.budget.tokens_out
    assert len(orch.state.candidates) > 3 and 0.85 * 6000 <= used <= 6000 * 1.15
    assert orch.state.current_state in (RunStateName.DONE, RunStateName.DONE_WITH_FAILURES)


# --------------------------------------------------------------------------- scoring


def test_heldout_scoring_only_after_final_state(dataset: Path, tmp_path: Path) -> None:
    orch, _, task = _run(dataset, tmp_path, "single", ("builder",))
    limits = ExecLimits()
    sc = asyncio.run(scorer.score(LocalRunner(), task, orch.state, limits))
    assert sc.usable_hidden == 4 and not sc.pass_all and 0 < sc.pass_rate < 1  # seeded neighbour-scan bug
    orch.state.current_state = RunStateName.EVALUATE
    with pytest.raises(RuntimeError, match="final state"):
        asyncio.run(scorer.score(LocalRunner(), task, orch.state, limits))
    with pytest.raises(RuntimeError, match="final state"):
        asyncio.run(scorer.label_generated_tests(LocalRunner(), task, orch.state, limits))


def test_reference_labels_find_invalid_generated_tests(dataset: Path, tmp_path: Path) -> None:
    orch, _, task = _run(dataset, tmp_path, "adversarial", ("builder", "skeptic"), task_id="HumanEval/2")
    labels = asyncio.run(scorer.label_generated_tests(LocalRunner(), task, orch.state, ExecLimits()))
    by_args = {json.dumps(orch.state.test(x.test_id).input.args): x for x in labels}
    # regression: the bare reference returns -0.5 (= the test's expectation), but -1.5 violates the input
    # contract (number > 0), so the test is invalid; the adjudicator accepted it: a false positive
    assert by_args["[-1.5]"].truly_valid is False and by_args["[-1.5]"].accepted is True
    assert by_args["[1.25]"].truly_valid and by_args["[1.25]"].accepted


def test_precision_recall_and_bootstrap() -> None:
    assert precision_recall([(True, True), (False, True), (True, False), (False, False)]) == (0.5, 0.5)
    assert precision_recall([]) == (None, None)
    m, lo, hi = bootstrap_ci([0, 1, 1, 1])
    assert m == 0.75 and 0 <= lo <= m <= hi <= 1 and bootstrap_ci([0, 1, 1, 1]) == (m, lo, hi)
    assert bootstrap_ci([2.0, 2.0]) == (2.0, 2.0, 2.0)


# --------------------------------------------------------------------------- CLI + index


def test_bench_cli_mock_three_tasks(dataset: Path, tmp_path: Path) -> None:
    proc = cli("bench", "B1,B2,C1", "--tasks", "3", "--repeats", "1", "--mock", "--unsafe-local",
               "--dataset", str(dataset), runs_dir=tmp_path / "runs", env={"AVA_BENCH_DIR": str(tmp_path)},
               timeout=600)
    assert proc.returncode == 0, proc.stdout[-3000:]
    (bench_dir,) = [p for p in tmp_path.iterdir() if p.name != "runs"]
    summary = (bench_dir / "summary.md").read_text()
    for needle in ("held-out pass@1", "bootstrap 95% CI", "C4 measured average", "within +-15%", "Limitations",
                   "contamination", "./ava bench all --tasks 30", "adjudicator = mock:mock"):
        assert needle in summary, needle
    con = sqlite3.connect(bench_dir / "index.sqlite")
    rows = con.execute("SELECT config, COUNT(*) FROM runs GROUP BY config ORDER BY config").fetchall()
    assert rows == [("B1", 3), ("B2", 3), ("C1", 3), ("C4", 3)]
    b1 = con.execute("SELECT AVG(heldout_pass_all) FROM runs WHERE config='B1'").fetchone()[0]
    b2 = con.execute("SELECT AVG(heldout_pass_all) FROM runs WHERE config='B2'").fetchone()[0]
    assert b1 < b2  # seeded: B1's single attempt on HumanEval/0 is wrong, B2 repairs it
    before = con.execute("SELECT * FROM runs ORDER BY run_dir").fetchall()
    con.close()
    build(bench_dir)  # the index is rebuilt from the run folders alone
    con = sqlite3.connect(bench_dir / "index.sqlite")
    assert con.execute("SELECT * FROM runs ORDER BY run_dir").fetchall() == before


def test_bench_refuses_real_spending_without_confirmation(dataset: Path, tmp_path: Path) -> None:
    proc = cli("bench", "B1", "--tasks", "1", "--unsafe-local", "--dataset", str(dataset), runs_dir=tmp_path,
               env={"AVA_BENCH_DIR": str(tmp_path), "ANTHROPIC_API_KEY": "sk-test-not-real"})
    assert proc.returncode == 2
    assert "refusing to spend real money without --confirm-spend" in proc.stdout
    assert not any(tmp_path.iterdir())


def test_bench_runs_on_real_dataset_file_if_downloaded(tmp_path: Path) -> None:
    try:
        tasks = heldout.select(heldout.load(), 30)
    except heldout.DatasetMissing:
        pytest.skip("HumanEval+ Mini not downloaded (bench/data is git-ignored); see README")
    assert len(tasks) == 30 and tasks[0].task_id == "HumanEval/0"
    assert all(heldout.public_task(t).trusted_tests for t in tasks)


def test_total_limit_rule() -> None:
    from ava.bench.runner import may_start

    assert may_start(0.0, 0.25, None) and may_start(0.50, 0.25, 0.75) and not may_start(0.5001, 0.25, 0.75)
    assert may_start(0.0, 0.25, 0.25) and not may_start(0.0, 0.26, 0.25)


def test_bench_stops_at_the_hard_total_limit(dataset: Path, tmp_path: Path) -> None:
    # every run may spend up to its $0.20 cap, so after one run that spent anything a second would not fit
    proc = cli("bench", "B1", "--tasks", "3", "--repeats", "1", "--mock", "--unsafe-local", "--budget", "0.2",
               "--max-total", "0.2", "--dataset", str(dataset), runs_dir=tmp_path / "runs",
               env={"AVA_BENCH_DIR": str(tmp_path)}, timeout=600)
    assert proc.returncode == 0, proc.stdout[-3000:]
    assert "2 run(s) not started: the total limit $0.20 was reached" in proc.stdout
    (bench_dir,) = [p for p in tmp_path.iterdir() if p.name != "runs"]
    con = sqlite3.connect(bench_dir / "index.sqlite")
    assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    summary = (bench_dir / "summary.md").read_text()
    assert "of a hard limit of $0.20" in summary and "Stopped early:** 2 run(s)" in summary


def test_bench_states_the_total_before_spending(dataset: Path, tmp_path: Path) -> None:
    env = {"AVA_BENCH_DIR": str(tmp_path), "ANTHROPIC_API_KEY": "sk-test-not-real"}
    proc = cli("bench", "B1,C2", "--tasks", "3", "--repeats", "1", "--unsafe-local", "--budget", "0.25",
               "--max-total", "0.75", "--dataset", str(dataset), runs_dir=tmp_path, env=env)
    assert proc.returncode == 2 and "9 runs, each capped at $0.25; at most $0.75 in total" in proc.stdout
    proc = cli("bench", "B1", "--tasks", "1", "--unsafe-local", "--budget", "0.5", "--max-total", "0.25",
               "--dataset", str(dataset), runs_dir=tmp_path, env=env)
    assert proc.returncode == 2 and "not even one run could start" in proc.stdout
    proc = cli("bench", "B1", "--tasks", "1", "--mock", "--unsafe-local", "--budget", "0.05",
               "--dataset", str(dataset), runs_dir=tmp_path, env=env)  # mock synthesizer: 16000 tokens x $5/M = $0.08
    assert proc.returncode == 2 and "below the most one call can cost ($0.08" in proc.stdout
    assert not any(tmp_path.iterdir())
