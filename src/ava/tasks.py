"""Load a task from ``examples/<task>/task.toml`` into a TaskSpec (version 1)."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from ava.models import (CheckerOracle, ExactOracle, Performance, Phase, PropertyOracle, RaisesOracle, TaskSpec,
                        TestCase, TestInput, Trust, TestStatus)


class TaskError(Exception):
    """The task file is invalid."""


def _trusted_test(i: int, raw: dict[str, Any]) -> TestCase:
    inp = TestInput(args=raw.get("args", []), kwargs=raw.get("kwargs", {}))
    if "expect" in raw:
        oracle: Any = ExactOracle(value=raw["expect"])
    elif "raises" in raw:
        oracle = RaisesOracle(exception=raw["raises"])
    elif raw.get("checker"):
        oracle = CheckerOracle()
    elif "property" in raw:
        oracle = PropertyOracle(name=raw["property"], param=raw.get("param"))
    else:
        raise TaskError(f"trusted_tests[{i}] needs one of expect / raises / checker / property")
    return TestCase(author="user", phase=Phase.USER, input=inp, oracle=oracle, rationale=raw.get("note", ""),
                    status=TestStatus.ACCEPTED, trust=Trust.TRUSTED, spec_reference="trusted user test")


def load_task(task_dir: Path) -> TaskSpec:
    """Parse and validate task.toml. Trusted validator/checker sources are compiled to catch typos."""
    path = Path(task_dir) / "task.toml"
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError as e:
        raise TaskError(f"no task.toml in {task_dir}") from e
    except tomllib.TOMLDecodeError as e:
        raise TaskError(f"{path}: invalid TOML: {e}") from e
    tests = [_trusted_test(i, t) for i, t in enumerate(raw.pop("trusted_tests", []))]
    perf = raw.pop("performance", None)
    try:
        spec = TaskSpec(**raw, trusted_tests=tests, performance=Performance(**perf) if perf else None)
    except Exception as e:  # pydantic ValidationError -> readable task error
        raise TaskError(f"{path}: {e}") from e
    for field in ("input_validator", "output_checker"):
        src = getattr(spec, field)
        if src:
            try:
                compile(src, f"<{field}>", "exec")
            except SyntaxError as e:
                raise TaskError(f"{path}: {field} does not compile: {e}") from e
    if not spec.signature.lstrip().startswith(f"def {spec.function_name}("):
        raise TaskError(f"{path}: signature must start with 'def {spec.function_name}('")
    return spec
