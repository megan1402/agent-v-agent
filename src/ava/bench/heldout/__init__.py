"""Held-out data: the ONLY code that opens the benchmark dataset (hidden tests + reference solutions).

Dataset: EvalPlus HumanEval+ "Mini" v0.1.10 (Apache-2.0), file ``HumanEvalPlus-Mini-v0.1.10.jsonl.gz``.
Agents only ever receive :func:`public_task` output (the original HumanEval prompt: signature, docstring
and its examples). Hidden inputs and the reference solution are used only by :mod:`.scorer`, after a run
has reached a final state. ``tests/test_p6_bench.py`` checks statically that agents, providers,
adjudication, synthesis and the orchestrator never import this package.
"""

from __future__ import annotations

import ast
import gzip
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ava.models import ExactOracle, Phase, TaskSpec, TestCase, TestInput, Trust, TestStatus

DATA_DIR = Path(__file__).resolve().parents[4] / "bench" / "data"
DATASET_FILE = "HumanEvalPlus-Mini-v0.1.10.jsonl.gz"
DATASET_URL = ("https://github.com/evalplus/humanevalplus_release/releases/download/v0.1.10/"
               "HumanEvalPlus-Mini.jsonl.gz")
# EvalPlus checks these with task-specific code (not output equality); exact comparison would be unfair.
SPECIAL_CHECKS = {"HumanEval/32"}
FLOAT_TOLERANCE = 1e-6  # EvalPlus compares floats approximately; documented in DECISIONS.md


@dataclass(frozen=True)
class HiddenTask:
    task_id: str
    prompt: str
    entry_point: str
    reference: str  # prompt + canonical solution: a complete module
    reference_with_contract: str  # same, with the dataset's input-contract asserts first
    hidden_inputs: list[list[Any]]
    atol: float


class DatasetMissing(Exception):
    pass


def dataset_path(path: Optional[Path] = None) -> Path:
    p = Path(path) if path else DATA_DIR / DATASET_FILE
    if not p.is_file():
        raise DatasetMissing(
            f"benchmark dataset not found at {p}. Download it (Apache-2.0) with:\n"
            f"  mkdir -p bench/data && curl -L -o bench/data/{DATASET_FILE} {DATASET_URL}")
    return p


def load(path: Optional[Path] = None) -> dict[str, HiddenTask]:
    """All tasks, in dataset order."""
    out: dict[str, HiddenTask] = {}
    with gzip.open(dataset_path(path), "rt") as f:
        for line in f:
            r = json.loads(line)
            out[r["task_id"]] = HiddenTask(
                task_id=r["task_id"], prompt=r["prompt"], entry_point=r["entry_point"],
                reference=r["prompt"] + r["canonical_solution"],
                reference_with_contract=r["prompt"] + r.get("contract", "") + r["canonical_solution"],
                hidden_inputs=[list(x) for x in r["base_input"] + r["plus_input"]], atol=float(r.get("atol") or 0))
    return out


def _signature(prompt: str, name: str) -> str:
    for node in ast.walk(ast.parse(prompt)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            node.body, node.decorator_list = [ast.Expr(ast.Constant(...))], []
            return ast.unparse(node).split("\n")[0].rstrip(":")
    raise ValueError(f"no function {name} in prompt")


def doctest_examples(prompt: str, name: str) -> list[tuple[list[Any], Any]]:
    """``>>> name(literal args)`` followed by a literal result line. Unparseable examples are skipped."""
    lines = [ln.strip() for ln in prompt.splitlines()]
    out = []
    for i, ln in enumerate(lines[:-1]):
        if not ln.startswith(">>> ") or not lines[i + 1] or lines[i + 1].startswith(">>>"):
            continue
        try:
            call = ast.parse(ln[4:], mode="eval").body
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == name
                    and not call.keywords):
                continue
            args = [ast.literal_eval(a) for a in call.args]
            expected = ast.literal_eval(lines[i + 1])
        except (SyntaxError, ValueError):
            continue
        out.append((args, expected))
    return out


def public_task(task: HiddenTask) -> TaskSpec:
    """What the agents may see: the original prompt and its own examples (as trusted tests)."""
    trusted = []
    for args, expected in doctest_examples(task.prompt, task.entry_point):
        t = TestCase(author="task", phase=Phase.USER, input=TestInput(args=args), oracle=ExactOracle(value=expected),
                     rationale="example from the task's docstring", status=TestStatus.ACCEPTED, trust=Trust.TRUSTED)
        if t.id not in {x.id for x in trusted}:
            trusted.append(t)
    return TaskSpec(
        task_id=task.task_id.replace("/", "_"), title=f"{task.task_id}: {task.entry_point}",
        description="Implement the function below so that it behaves as its docstring says.\n\n" + task.prompt,
        function_name=task.entry_point, signature=_signature(task.prompt, task.entry_point),
        constraints=["Return a complete, self-contained module: include the imports and any helper "
                     "functions shown in the prompt."],
        float_tolerance=FLOAT_TOLERANCE, trusted_tests=trusted)


def select(tasks: dict[str, HiddenTask], n: int) -> list[HiddenTask]:
    """The first ``n`` tasks (dataset order) that have at least one parseable docstring example and no
    task-specific checker. Deterministic, so every configuration sees the same subset."""
    picked = [t for t in tasks.values()
              if t.task_id not in SPECIAL_CHECKS and doctest_examples(t.prompt, t.entry_point)]
    return picked[:n]
