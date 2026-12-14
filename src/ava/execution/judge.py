"""Host-side judge: turns RAW sandbox outcomes into ExecResults by applying oracles.

Never imports or runs candidate code. It may run the task's TRUSTED ``output_checker``
(written by the user) on decoded output data.
"""

from __future__ import annotations

import copy
import math
import types
from typing import Any, Callable, Optional

from ava.execution.harness import decode_value, encode_value
from ava.models import ExecResult, ExecStatus, TaskSpec, TestCase

RESOURCE_EXCEPTIONS = {"MemoryError", "RecursionError"}


def normalize(value: Any) -> Any:
    """Canonical tagged form (sorted sets, tuple tags...). Raises ValueError if undecodable."""
    return encode_value(decode_value(value))


def values_equal(expected: Any, actual: Any, tol: Optional[float]) -> bool:
    """Strict structural equality over normalized tagged JSON. bool != int; int != float unless tol."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        if tol is None:
            return type(expected) is type(actual) and expected == actual
        if isinstance(expected, int) and isinstance(actual, int):
            return expected == actual
        return math.isclose(float(expected), float(actual), rel_tol=tol, abs_tol=tol)
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(
            values_equal(e, a, tol) for e, a in zip(expected, actual, strict=True))
    if isinstance(expected, dict) and isinstance(actual, dict):
        if expected.keys() != actual.keys():
            return False
        return all(values_equal(expected[k], actual[k], tol) for k in expected)
    return type(expected) is type(actual) and expected == actual


def load_trusted_function(source: str, preferred: str) -> Callable[..., Any]:
    """Exec TRUSTED user source (validator/checker) and return the named function."""
    namespace: dict[str, Any] = {}
    exec(compile(source, f"<trusted {preferred}>", "exec"), namespace)  # noqa: S102 - trusted user code
    fn = namespace.get(preferred)
    if not callable(fn):
        funcs = [v for k, v in namespace.items() if isinstance(v, types.FunctionType) and not k.startswith("_")]
        if len(funcs) != 1:
            raise ValueError(f"trusted source must define '{preferred}(...)'")
        fn = funcs[0]
    return fn


def run_checker(spec: TaskSpec, test: TestCase, output: Any) -> tuple[bool, str]:
    """Apply the trusted output_checker(input, output) -> bool."""
    if not spec.output_checker:
        return False, "task has no output_checker"
    fn = load_trusted_function(spec.output_checker, "checker")
    inp = {"args": decode_value(copy.deepcopy(test.input.args)),
           "kwargs": decode_value(copy.deepcopy(test.input.kwargs))}
    try:
        ok = fn(inp, output)
    except Exception as e:  # noqa: BLE001 - a checker crash on odd output means "not acceptable"
        return False, f"checker raised {type(e).__name__}: {e}"
    return bool(ok) and ok is not NotImplemented, ""


def _repr(value: Any) -> str:
    try:
        return repr(decode_value(value))[:500]
    except Exception:  # noqa: BLE001
        return repr(value)[:500]


def judge(raw: dict[str, Any], test: TestCase, spec: TaskSpec, candidate_id: str,
          suite_version: int) -> ExecResult:
    """Classify one raw outcome against the test's oracle."""
    base = dict(candidate_id=candidate_id, test_id=test.id, suite_version=suite_version,
                duration_ms=raw.get("duration_ms"), note=raw.get("note", "") or "")
    outcome = raw.get("outcome")
    oracle = test.oracle
    if outcome == "timeout":
        return ExecResult(status=ExecStatus.TIMEOUT, **base)
    if outcome == "resource_limit":
        return ExecResult(status=ExecStatus.RESOURCE_LIMIT, **base)
    if outcome == "infra_error":
        return ExecResult(status=ExecStatus.INFRA_ERROR, **base)
    if outcome not in ("returned", "raised"):
        base["note"] = base["note"] or "corrupted result channel"
        if "corrupted result channel" not in base["note"]:
            base["note"] = "corrupted result channel: " + base["note"]
        return ExecResult(status=ExecStatus.UNEXPECTED_EXCEPTION, **base)

    if outcome == "raised":
        exc_type = str(raw.get("exc_type", "?"))
        mro = [str(x) for x in raw.get("exc_mro", [exc_type])]
        msg = str(raw.get("message", ""))[:2000]
        common = dict(exception_type=exc_type, message=msg, raw_output_repr=f"raised {exc_type}: {msg}"[:500])
        if oracle.kind == "raises" and oracle.exception in mro:
            return ExecResult(status=ExecStatus.PASSED, **common, **base)
        if oracle.kind == "probe":
            base["note"] = (base["note"] + " probe: no oracle (not a correctness result)").strip()
            return ExecResult(status=ExecStatus.PASSED, **common, **base)
        status = ExecStatus.RESOURCE_LIMIT if exc_type in RESOURCE_EXCEPTIONS else ExecStatus.UNEXPECTED_EXCEPTION
        return ExecResult(status=status, **common, **base)

    # returned a value
    value = raw.get("value")
    common = dict(raw_output=value, raw_output_repr=_repr(value))
    if oracle.kind == "probe":
        base["note"] = (base["note"] + " probe: no oracle (not a correctness result)").strip()
        return ExecResult(status=ExecStatus.PASSED, **common, **base)
    if oracle.kind == "raises":
        return ExecResult(status=ExecStatus.WRONG_OUTPUT, message=f"expected {oracle.exception} to be raised",
                          **common, **base)
    if oracle.kind == "exact":
        try:
            actual = normalize(value)
            expected = normalize(oracle.value)
        except (ValueError, TypeError) as e:
            return ExecResult(status=ExecStatus.WRONG_OUTPUT, message=f"output not comparable: {e}",
                              **common, **base)
        ok = values_equal(expected, actual, spec.float_tolerance)
        return ExecResult(status=ExecStatus.PASSED if ok else ExecStatus.WRONG_OUTPUT,
                          message="" if ok else f"expected {_repr(expected)}", **common, **base)
    if oracle.kind == "checker":
        try:
            output = decode_value(value)
        except (ValueError, TypeError) as e:
            return ExecResult(status=ExecStatus.WRONG_OUTPUT, message=f"output not decodable: {e}",
                              **common, **base)
        ok, why = run_checker(spec, test, output)
        return ExecResult(status=ExecStatus.PASSED if ok else ExecStatus.WRONG_OUTPUT,
                          message="" if ok else (why or "output rejected by trusted checker"), **common, **base)
    if oracle.kind == "property":
        if oracle.name == "no_mutation":
            try:
                same = (normalize(raw.get("post_args")) == normalize(test.input.args)
                        and normalize(raw.get("post_kwargs", {})) == normalize(test.input.kwargs))
            except (ValueError, TypeError):
                same = False
            return ExecResult(status=ExecStatus.PASSED if same else ExecStatus.WRONG_OUTPUT,
                              message="" if same else "input arguments were mutated", **common, **base)
        if oracle.name == "max_time_ms":
            limit = float(oracle.param or 0)
            took = raw.get("duration_ms")
            if took is not None and took <= limit:
                return ExecResult(status=ExecStatus.PASSED, **common, **base)
            return ExecResult(status=ExecStatus.TIMEOUT, message=f"took {took} ms > {limit} ms",
                              **common, **base)
    return ExecResult(status=ExecStatus.WRONG_OUTPUT, message=f"unknown oracle {oracle!r}", **common, **base)
