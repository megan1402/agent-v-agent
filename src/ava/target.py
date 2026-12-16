"""Bug-hunt targets: turn an existing Python file + function name into a TaskSpec and a fixed candidate.

The requirements come ONLY from what the developer wrote down: the docstring, its doctest examples
(which become trusted tests) and an optional notes file. The code itself is never used as its own
specification: that would make every behaviour "correct" by definition.
"""

from __future__ import annotations

import ast
import doctest
import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ava.execution.harness import encode_value
from ava.models import (ExactOracle, Phase, RaisesOracle, TaskSpec, TestCase, TestInput, TestStatus, Trust)

MAX_SOURCE_BYTES = 200_000


class TargetError(Exception):
    """The file or function cannot be hunted (the message says why and what to do)."""


@dataclass
class Target:
    path: Path
    function: str
    source: str
    sha256: str
    line: int
    spec: TaskSpec
    skipped_examples: list[str]


def public_functions(tree: ast.Module) -> list[str]:
    return [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not n.name.startswith("_")]


def _signature(fn: ast.FunctionDef) -> str:
    """``def name(params) -> ret`` (no decorators, no body), as the rest of ava expects."""
    stub = ast.FunctionDef(name=fn.name, args=fn.args, body=[ast.Pass()], decorator_list=[], returns=fn.returns,
                           type_comment=None, type_params=getattr(fn, "type_params", []))
    text = ast.unparse(ast.fix_missing_locations(ast.Module(body=[stub], type_ignores=[])))
    head = text.split("\n", 1)[0]
    return head[:-1] if head.endswith(":") else head


def _non_stdlib_imports(tree: ast.Module) -> list[str]:
    bad: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                bad.add("." * node.level + (node.module or ""))
                continue
            names = [node.module or ""]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            if top and top not in sys.stdlib_module_names and top != "__future__":
                bad.add(top)
    return sorted(bad)


def _literal_call(source: str, function: str) -> Optional[tuple[list[Any], dict[str, Any]]]:
    """``function(<literals>)`` -> (args, kwargs); anything else -> None."""
    try:
        expr = ast.parse(source.strip(), mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == function):
        return None
    try:
        args = [ast.literal_eval(a) for a in expr.args if not isinstance(a, ast.Starred)]
        if len(args) != len(expr.args) or any(k.arg is None for k in expr.keywords):
            return None
        kwargs = {k.arg: ast.literal_eval(k.value) for k in expr.keywords}
    except (ValueError, SyntaxError, TypeError):
        return None
    return args, kwargs  # type: ignore[return-value]


def doctest_tests(docstring: str, function: str) -> tuple[list[TestCase], list[str]]:
    """Doctest examples -> trusted tests. Returns (tests, examples that could not be used, with reason)."""
    tests: list[TestCase] = []
    skipped: list[str] = []
    try:
        examples = doctest.DocTestParser().get_examples(docstring)
    except ValueError as e:
        return [], [f"docstring examples could not be parsed: {e}"]
    for ex in examples:
        src = ex.source.strip()
        call = _literal_call(src, function)
        if call is None:
            skipped.append(f"{src!r}: not a single call of {function}() with literal arguments")
            continue
        args, kwargs = call
        try:
            inp = TestInput(args=encode_value(args), kwargs=encode_value(kwargs))
        except (ValueError, TypeError) as e:
            skipped.append(f"{src!r}: arguments cannot be encoded ({e})")
            continue
        if ex.exc_msg is not None:
            exc = ex.exc_msg.split(":", 1)[0].strip().rsplit(".", 1)[-1]
            if not exc.isidentifier():
                skipped.append(f"{src!r}: unrecognised exception line {ex.exc_msg.strip()!r}")
                continue
            oracle: Any = RaisesOracle(exception=exc)
        else:
            want = ex.want.strip()
            if not want:
                skipped.append(f"{src!r}: no expected output shown (returns None or prints)")
                continue
            try:
                oracle = ExactOracle(value=encode_value(ast.literal_eval(want)))
            except (ValueError, SyntaxError, TypeError):
                skipped.append(f"{src!r}: expected output {want!r} is not a Python literal")
                continue
        tests.append(TestCase(author="user", phase=Phase.USER, input=inp, oracle=oracle,
                              rationale="docstring example", status=TestStatus.ACCEPTED, trust=Trust.TRUSTED,
                              spec_reference=f">>> {src}"))
    return tests, skipped


def load_target(path: Path, function: Optional[str] = None, notes: Optional[str] = None) -> Target:
    """Parse ``path`` and build the hunt spec for ``function``. Never imports or runs the file."""
    path = Path(path).resolve()
    if not path.is_file():
        raise TargetError(f"no such file: {path}")
    if path.suffix != ".py":
        raise TargetError(f"{path.name}: only Python files (.py) can be hunted")
    raw = path.read_bytes()
    if len(raw) > MAX_SOURCE_BYTES:
        raise TargetError(f"{path.name} is {len(raw)} bytes; the limit is {MAX_SOURCE_BYTES} (self-contained modules)")
    source = raw.decode("utf-8")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        raise TargetError(f"{path.name} does not parse: {e}") from e
    funcs = public_functions(tree)
    if function is None:
        if len(funcs) != 1:
            raise TargetError(f"{path.name} has {len(funcs)} public top-level functions "
                              f"({', '.join(funcs) or 'none'}); choose one with --function")
        function = funcs[0]
    node = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name == function), None)
    if node is None:
        raise TargetError(f"{path.name} has no top-level function '{function}' "
                          f"(public functions: {', '.join(funcs) or 'none'}; methods are not supported yet)")
    if isinstance(node, ast.AsyncFunctionDef):
        raise TargetError(f"'{function}' is async; only plain functions are supported")
    bad = _non_stdlib_imports(tree)
    if bad:
        raise TargetError(f"{path.name} imports {', '.join(bad)}, which the sandbox does not have. Bug-hunt mode "
                          "currently supports self-contained modules that use only the Python standard library.")
    doc = ast.get_docstring(node) or ""
    trusted, skipped = doctest_tests(doc, function)
    parts = [doc.strip() or "(The function has no docstring. Its intended behaviour is not written down, so most "
             "claims about it can only be questions for the developer.)"]
    if notes and notes.strip():
        parts.append("Additional requirements from the developer:\n" + notes.strip())
    spec = TaskSpec(task_id=f"{path.stem}.{function}", title=f"Review of {function}() in {path.name}",
                    description="\n\n".join(parts), function_name=function, signature=_signature(node),
                    trusted_tests=trusted)
    return Target(path=path, function=function, source=source, sha256=hashlib.sha256(raw).hexdigest(),
                  line=node.lineno, spec=spec, skipped_examples=skipped)
