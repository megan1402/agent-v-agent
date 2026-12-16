"""Structured findings for bug-hunt runs: classification, findings.json, repro_test.py, repair artefacts.

Pure functions over a RunState (no LLM calls, no execution). A failing test is never a "confirmed bug" by
itself; the category depends on how well the expected behaviour is established (see ``classify``).
"""

from __future__ import annotations

import difflib
import json
import math
import re
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ava import evaluation as E
from ava.agents.prompts import oracle_text, render_spec
from ava.execution.harness import decode_value
from ava.models import Adjudication, ExecResult, ExecStatus, Phase, RunState, TestCase, TestStatus, Trust

TARGET_ID = "target"
Category = Literal["confirmed_bug", "potential_bug", "spec_ambiguity", "performance_concern", "security_concern",
                   "unverified", "invalid"]
CATEGORY_ORDER: list[str] = ["confirmed_bug", "potential_bug", "performance_concern", "security_concern",
                             "spec_ambiguity", "unverified", "invalid"]
CATEGORY_TITLES = {
    "confirmed_bug": "Confirmed bugs",
    "potential_bug": "Potential bugs",
    "performance_concern": "Performance concerns",
    "security_concern": "Security concerns",
    "spec_ambiguity": "Specification ambiguities",
    "unverified": "Unverified findings",
    "invalid": "Invalid findings (claims that did not hold up)",
}
LIMITATIONS = [
    "Requirements come only from the docstring, its examples and the developer's notes; behaviour they do not "
    "describe is reported as an ambiguity, not a bug.",
    "Only the given top-level function is called, with JSON-encodable arguments; state, I/O and other functions "
    "are tested only through it.",
    "Passing every test is evidence, not proof: the absence of findings does not mean the function is correct.",
    "Security concerns are not detected yet (the category exists for the report format).",
    "Severity is a heuristic (crash or wrong result = high, timeout or resource limit = medium).",
]
MIN_QUOTE_CHARS = 12


class Finding(BaseModel):
    id: str
    category: Category
    severity: Literal["high", "medium", "low", "info", "none"]
    confidence: Literal["high", "medium", "low"]
    title: str
    location: str
    requirement: str
    test_id: str
    input: dict[str, Any]
    call: str
    expected: str
    actual: str
    execution_status: str
    evidence: list[str] = Field(default_factory=list)
    found_by: list[str] = Field(default_factory=list)
    reasoning: str = ""
    repaired: Optional[bool] = None
    repro: Optional[str] = None


# --------------------------------------------------------------------------- helpers


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def quote_in_spec(quote: str, state: RunState) -> bool:
    """Deterministic check: does the clause the adjudicator relied on appear verbatim in the specification?"""
    q = _norm(quote).strip("\"'`“”‘’ ").rstrip(".;:,")
    return len(q) >= MIN_QUOTE_CHARS and q in _norm(render_spec(state.spec))


def requirement_grounding(adj: Optional[Adjudication], t: TestCase, state: RunState) -> tuple[bool, str]:
    """Is the expected behaviour established by the WRITTEN specification? (established, explanation)

    explicit: the quoted clause appears verbatim. derived: every premise appears verbatim and the derivation is
    written down (the logic itself is checked by the independent cross-check, not here). inferred, or nothing
    verifiable: not established, so the finding stays a potential bug."""
    basis = adj.requirement_basis if adj else ""
    if basis == "inferred":
        return False, "the adjudicator says the requirement is inferred, not written in the specification"
    if basis == "derived":
        premises = adj.premises if adj else []
        if not premises:
            return False, "a derivation was claimed but no premises were quoted"
        bad = next((p for p in premises if not quote_in_spec(p, state)), None)
        if bad is not None:
            return False, f"the premise {bad!r} does not appear verbatim in the specification"
        if not (adj and adj.derivation.strip()):
            return False, "premises were quoted but the derivation is missing"
        quoted = "; ".join(repr(p) for p in premises)
        return True, f"derived from clauses quoted verbatim from the specification ({quoted}): {adj.derivation}"
    quote = (adj.spec_reference if adj else "") or t.spec_reference
    if quote and quote_in_spec(quote, state):
        return True, f"the requirement it relies on is quoted verbatim from the specification: {quote!r}"
    return False, (f"the quoted requirement {quote!r} does not appear verbatim in the specification" if quote
                   else "no requirement was quoted")


def answered_for(state: RunState, test_id: str) -> Optional[str]:
    for q in state.clarifications:
        if q.answer and test_id in q.affects_test_ids:
            return f"developer answered {q.id}: {q.question} -> {q.answer}"
    return None


def py_literal(value: Any) -> str:
    """Python source for a decoded test value (repr, except for non-finite floats)."""
    if isinstance(value, float) and not math.isfinite(value):
        return f"float({str(value)!r})"
    if isinstance(value, list):
        return "[" + ", ".join(py_literal(v) for v in value) + "]"
    if isinstance(value, tuple):
        inner = ", ".join(py_literal(v) for v in value)
        return f"({inner},)" if len(value) == 1 else f"({inner})"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{py_literal(k)}: {py_literal(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (set, frozenset)):
        items = sorted((py_literal(v) for v in value))
        return ("frozenset(" if isinstance(value, frozenset) else "") + (
            "{" + ", ".join(items) + "}" if items else "set()") + (")" if isinstance(value, frozenset) else "")
    return repr(value)


def call_text(function: str, t: TestCase) -> str:
    try:
        args, kwargs = decode_value(t.input.args), decode_value(t.input.kwargs)
    except (ValueError, TypeError):
        return f"{function}(<undecodable input>)"
    parts = [py_literal(a) for a in args] + [f"{k}={py_literal(v)}" for k, v in kwargs.items()]
    return f"{function}({', '.join(parts)})"


def actual_text(r: Optional[ExecResult]) -> str:
    if r is None:
        return "not executed"
    if r.exception_type:
        return f"raised {r.exception_type}: {r.message}"[:300]
    if r.status == ExecStatus.TIMEOUT:
        return f"timed out ({r.message or r.note or 'no result within the limit'})"[:300]
    if r.status == ExecStatus.RESOURCE_LIMIT:
        return f"hit a resource limit ({r.note or r.message})"[:300]
    return f"returned {r.raw_output_repr}"[:300]


def primary_adjudication(t: TestCase) -> Optional[Adjudication]:
    """The adjudicator's own verdict (the latest LLM-layer one), not a later cross-check that replaced it."""
    for adj in reversed(t.adjudication_history):
        if adj.layer in ("llm", "investigation"):
            return adj
    return t.adjudication


def _finders(t: TestCase) -> list[str]:
    return [t.author, *t.co_discoverers]


def _reasoning(t: TestCase) -> str:
    primary = primary_adjudication(t)
    bits = [f"rationale: {t.rationale}" if t.rationale else ""]
    for adj in [primary, t.adjudication if t.adjudication is not primary else None]:
        if adj is not None and adj.reasoning:
            bits.append(f"{adj.layer} ({adj.verdict}, {adj.confidence}): {adj.reasoning}")
    return " | ".join(b for b in bits if b)[:800]


def _title(t: TestCase, r: Optional[ExecResult]) -> str:
    if r is not None and r.status == ExecStatus.UNEXPECTED_EXCEPTION:
        return f"crashes with {r.exception_type or 'an exception'} on a valid input"
    if t.oracle.kind == "raises":
        if r is not None and r.exception_type:
            return f"raises {r.exception_type} instead of {t.oracle.exception}"
        return f"accepts an input it should reject with {t.oracle.exception}"
    if t.oracle.kind == "property":
        return f"violates the {t.oracle.name} property"
    return "returns the wrong value"


# --------------------------------------------------------------------------- classification


def classify(state: RunState) -> list[Finding]:
    """Every finding about the TARGET (the developer's code), most severe category first."""
    if not any(c.id == TARGET_ID for c in state.candidates):
        return []
    idx = E.index_results(state.results)
    spec = state.spec
    mode = state.mode
    location = f"{mode.get('target_file', '?')}::{spec.function_name} (line {mode.get('target_line', '?')})"
    recheck: dict[str, str] = mode.get("recheck", {})
    suite_ids = set(state.suite.test_ids) if state.suite else set()
    repaired = state.best_candidate_id if state.best_candidate_id and state.best_candidate_id != TARGET_ID else None
    raw: list[tuple[str, Finding]] = []

    def make(t: TestCase, category: str, severity: str, confidence: str, evidence: list[str],
             title: str) -> Finding:
        r = idx.get((TARGET_ID, t.id))
        fixed = None
        if repaired and category in ("confirmed_bug", "potential_bug", "performance_concern"):
            rr = idx.get((repaired, t.id))
            fixed = rr is not None and rr.status == ExecStatus.PASSED
        primary = primary_adjudication(t)
        req = (primary.spec_reference if primary and primary.spec_reference else t.spec_reference) or ""
        if t.trust == Trust.TRUSTED:
            req = f"docstring example: {t.spec_reference}"
        return Finding(id="", category=category, severity=severity, confidence=confidence,  # type: ignore[arg-type]
                       title=title, location=location, requirement=req[:400], test_id=t.id,
                       input={"args": t.input.args, "kwargs": t.input.kwargs}, call=call_text(spec.function_name, t),
                       expected=oracle_text(t.oracle), actual=actual_text(r),
                       execution_status=r.status.value if r else "not executed", evidence=evidence,
                       found_by=_finders(t), reasoning=_reasoning(t), repaired=fixed)

    for t in state.all_tests():
        r = idx.get((TARGET_ID, t.id))
        failed = r is not None and r.status not in (ExecStatus.PASSED, ExecStatus.INFRA_ERROR)
        key = f"{t.created_iteration:04d}|{t.id}"
        if t.is_probe:
            continue
        if t.id in suite_ids and failed:
            evidence: list[str] = []
            check = recheck.get(t.id, "")
            if check.startswith("flaky"):
                raw.append((key, make(t, "unverified", "low", "low", [check], "Failure did not reproduce "
                                      "consistently")))
                continue
            if check == "reproduced":
                evidence.append("failure reproduced on a second, fresh sandbox run")
            perf = r.status in (ExecStatus.TIMEOUT, ExecStatus.RESOURCE_LIMIT)  # type: ignore[union-attr]
            if t.trust == Trust.TRUSTED:
                evidence.insert(0, "violates an example written in the docstring (trusted requirement)")
                established = True
            elif (answer := answered_for(state, t.id)) is not None:
                evidence.insert(0, answer)
                established = True
            else:
                adj = primary_adjudication(t)
                strong = []
                if adj and adj.confidence == "high":
                    strong.append("adjudicator accepted the test with high confidence")
                elif adj:
                    evidence.append(f"adjudicator accepted the test ({adj.layer}, confidence {adj.confidence})")
                cross = any(f in t.flags for f in ("independent cross-check agreed", "possible shared bug"))
                if cross:
                    strong.append("an independent cross-check derived the same expected behaviour without "
                                  "seeing the test's expectation")
                grounded, why = requirement_grounding(adj, t, state)
                if grounded:
                    strong.append(why)
                established = len(strong) == 3 and check == "reproduced"
                missing = [m for ok, m in (
                    (adj is not None and adj.confidence == "high", "the adjudicator was not highly confident"),
                    (cross, "no independent cross-check agreed"),
                    (grounded, why),
                    (check == "reproduced", "the failure was not re-run")) if not ok]
                evidence = strong + evidence + ([f"not confirmed because {'; '.join(missing)}"] if missing else [])
            if perf:
                raw.append((key, make(t, "performance_concern", "medium", "high" if established else "medium",
                                      evidence, f"{r.status.value.replace('_', ' ')} on a valid input")))  # type: ignore[union-attr]
                continue
            crash = r.status == ExecStatus.UNEXPECTED_EXCEPTION  # type: ignore[union-attr]
            what = _title(t, r)
            if established:
                raw.append((key, make(t, "confirmed_bug", "high", "high", evidence, what)))
            else:
                raw.append((key, make(t, "potential_bug", "high" if crash else "medium", "medium", evidence,
                                      f"{what} (requirement not fully established)")))
        elif t.status in (TestStatus.AMBIGUOUS, TestStatus.UNRESOLVED) and failed:
            adj = t.adjudication
            q = adj.question_for_user if adj and adj.question_for_user else ""
            ev = ["the specification does not settle the expected behaviour"
                  + (f" (open question: {q})" if q else "")]
            raw.append((key, make(t, "spec_ambiguity", "info", "low", ev,
                                  "behaviour depends on an unwritten requirement")))
        elif t.status == TestStatus.REJECTED and (failed or t.phase == Phase.ATTACK):
            adj = t.adjudication
            ev = [f"rejected ({adj.layer if adj else '?'}): {adj.reasoning if adj else ''}"[:300]]
            raw.append((key, make(t, "invalid", "none", "high" if t.trust == Trust.DETERMINISTIC else "medium", ev,
                                  "claimed problem did not hold up")))
    raw.sort(key=lambda kv: (CATEGORY_ORDER.index(kv[1].category), kv[0]))
    out = []
    for i, (_, f) in enumerate(raw, 1):
        f.id = f"F{i}"
        if f.category in ("confirmed_bug", "potential_bug", "performance_concern"):
            f.repro = f"test_{f.id}" if f.execution_status != "timeout" else None
        out.append(f)
    return out


def counts(findings: list[Finding]) -> dict[str, int]:
    return {c: sum(1 for f in findings if f.category == c) for c in CATEGORY_ORDER}


def observations(state: RunState) -> list[dict[str, str]]:
    """Probes: inputs run without an expected value. Recorded behaviour, NOT findings."""
    idx = E.index_results(state.results)
    out = []
    for t in state.tests:
        if t.is_probe and not t.flags:
            out.append({"test_id": t.id, "call": call_text(state.spec.function_name, t),
                        "observed": actual_text(idx.get((TARGET_ID, t.id))), "by": t.author})
    return out


# --------------------------------------------------------------------------- artefacts


def report(state: RunState, findings: list[Finding]) -> dict[str, Any]:
    """Machine-readable report (findings.json). Never contains credentials or the full source."""
    mode = state.mode
    gen = [t for t in state.tests if t.author != "user"]
    repair = None
    if mode.get("repair"):
        best = state.best_candidate_id
        repair = {"requested": True, "accepted_candidate": best if best and best != TARGET_ID else None,
                  "rejected": [r.model_dump() for r in state.rejected_regressions],
                  "fixed_findings": [f.id for f in findings if f.repaired],
                  "files": ["repaired.py", "repair.diff"] if best and best != TARGET_ID else []}
    b = state.budget
    return {
        "format": "ava-findings/1",
        "run_id": state.run_id,
        "mode": "hunt",
        "state": state.current_state.value,
        "termination_reason": state.final_message,
        "target": {"file": mode.get("target_file"), "function": state.spec.function_name,
                   "line": mode.get("target_line"), "sha256": mode.get("target_sha256")},
        "agents": mode.get("models", {}),
        "requirement_sources": mode.get("requirement_sources", []),
        "spec_version": state.spec.version,
        "counts": counts(findings),
        "findings": [f.model_dump() for f in findings],
        "observations": observations(state),
        "tests": {"trusted": len(state.spec.trusted_tests), "generated": len(gen),
                  "by_status": E.status_counts(gen), "mandatory": len(state.suite.test_ids) if state.suite else 0},
        "clarifications": [{"id": q.id, "question": q.question, "options": q.options, "answer": q.answer}
                           for q in state.clarifications],
        "repair": repair,
        "cost": {"usage_reported_usd": round(b.usage_reported_usd, 6), "reserved_usd": round(b.total_reserved_usd, 6),
                 "tokens_in": b.tokens_in, "tokens_out": b.tokens_out, "budget_usd": b.max_cost_usd,
                 "llm_calls": sum(s.calls for s in b.per_stage.values())},
        "duration_s": _duration(state),
        "limitations": LIMITATIONS,
    }


def _duration(state: RunState) -> Optional[float]:
    from datetime import datetime

    if len(state.events) < 2:
        return None
    try:
        return (datetime.fromisoformat(state.events[-1].ts) - datetime.fromisoformat(state.events[0].ts)).total_seconds()
    except ValueError:
        return None


REPRO_HEADER = '''"""Counterexamples found by `ava hunt` (run {run_id}) in {function}() of {file}.

Each test encodes the behaviour the finding says the specification requires; it FAILS while the
problem is present. Prefer `./ava repro {run_id}`, which runs the same checks in the sandbox.
This file runs YOUR code on this machine (outside the sandbox), with the inputs shown below:
`python -m pytest {name}` or `python {name}`.
"""

import copy
import importlib.util
import math
import pathlib
import sys

TARGET = pathlib.Path({file!r})


def _function():
    sys.dont_write_bytecode = True  # leave no __pycache__ next to your file
    spec = importlib.util.spec_from_file_location("ava_target", TARGET)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, {function!r})


def _same(expected, actual):
    """Strict equality as ava judges it: True != 1, 3 != 3.0, tuples != lists."""
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, (list, tuple)):
        return len(expected) == len(actual) and all(_same(e, a) for e, a in zip(expected, actual))
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(_same(expected[k], actual[k]) for k in expected)
    if isinstance(expected, float) and math.isnan(expected):
        return math.isnan(actual)
    return expected == actual
'''

REPRO_MAIN = '''

if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                failed += 1
                print(f"FAIL {name}: {e}")
    raise SystemExit(1 if failed else 0)
'''


def repro_source(state: RunState, findings: list[Finding]) -> str:
    """repro_test.py: one test per reproducible finding (exact / raises / no_mutation oracles)."""
    tests = {t.id: t for t in state.all_tests()}
    blocks = [REPRO_HEADER.format(run_id=state.run_id, function=state.spec.function_name,
                                  file=state.mode.get("target_file", "?"), name="repro_test.py")]
    for f in findings:
        if not f.repro:
            continue
        t = tests[f.test_id]
        try:
            args, kwargs = decode_value(t.input.args), decode_value(t.input.kwargs)
        except (ValueError, TypeError):
            f.repro = None
            continue
        a = ", ".join([py_literal(x) for x in args] + [f"{k}={py_literal(v)}" for k, v in kwargs.items()])
        head = f'\n\ndef {f.repro}():\n    """{f.id} ({f.category}): {f.title}. Expected: {f.expected}."""\n'
        o = t.oracle
        if o.kind == "exact":
            expected = py_literal(decode_value(o.value))
            body = (f"    result = _function()({a})\n    expected = {expected}\n"
                    f"    assert _same(expected, result), f\"expected {{expected!r}}, got {{result!r}}\"\n")
        elif o.kind == "raises":
            body = (f"    try:\n        result = _function()({a})\n    except Exception as e:  # noqa: BLE001\n"
                    f"        names = [c.__name__ for c in type(e).__mro__]\n"
                    f"        assert {o.exception!r} in names, f\"expected {o.exception}, got {{type(e).__name__}}: {{e}}\"\n"
                    f"        return\n    raise AssertionError(f\"expected {o.exception} to be raised, got {{result!r}}\")\n")
        elif o.kind == "property" and o.name == "no_mutation":
            body = (f"    args, kwargs = [{', '.join(py_literal(x) for x in args)}], "
                    f"{py_literal(kwargs)}\n    before = copy.deepcopy((args, kwargs))\n"
                    f"    _function()(*args, **kwargs)\n    assert (args, kwargs) == before, \"arguments were mutated\"\n")
        else:
            f.repro = None
            continue
        blocks.append(head + body)
    blocks.append(REPRO_MAIN)
    return "".join(blocks)


def repair_diff(state: RunState) -> Optional[tuple[str, str]]:
    """(repaired source, unified diff) when a repair was accepted; else None."""
    best = state.best_candidate_id
    if not best or best == TARGET_ID:
        return None
    original = state.candidate(TARGET_ID).code
    repaired = state.candidate(best).code
    name = Path(str(state.mode.get("target_file", "target.py"))).name
    diff = "".join(difflib.unified_diff(original.splitlines(keepends=True), repaired.splitlines(keepends=True),
                                        fromfile=f"a/{name}", tofile=f"b/{name} (repaired by ava, not applied)"))
    return repaired, diff


# --------------------------------------------------------------------------- report text


def markdown_section(state: RunState, findings: list[Finding]) -> list[str]:
    c = counts(findings)
    out = ["## Findings (bug hunt)", "", f"Target: `{state.mode.get('target_file')}` :: `{state.spec.function_name}()`",
           "", "| category | count |", "|---|---|"]
    out += [f"| {CATEGORY_TITLES[k]} | {v} |" for k, v in c.items()]
    for cat in CATEGORY_ORDER:
        group = [f for f in findings if f.category == cat]
        if not group:
            continue
        out += ["", f"### {CATEGORY_TITLES[cat]}", ""]
        for f in group:
            fixed = "" if f.repaired is None else (" — fixed by the accepted repair" if f.repaired else
                                                   " — NOT fixed by the accepted repair")
            out += [f"- **{f.id}** [{f.severity}/{f.confidence}] {f.title}{fixed}",
                    f"  - call: `{f.call}`", f"  - expected: {f.expected}; actual: {f.actual}",
                    f"  - requirement: {f.requirement or '(none quoted)'}",
                    f"  - evidence: {'; '.join(f.evidence) or 'none'}",
                    f"  - found by: {', '.join(f.found_by)}" + (f"; reproduce: `{f.repro}` in repro_test.py"
                                                                if f.repro else "")]
    obs = observations(state)
    if obs:
        out += ["", "### Observations (probes: behaviour recorded without an expected value; not findings)", ""]
        out += [f"- `{o['call']}` -> {o['observed']} (by {o['by']})" for o in obs]
    out += ["", "Limitations:"] + [f"- {x}" for x in LIMITATIONS] + [""]
    return out


def summary_lines(findings: list[Finding]) -> list[str]:
    c = counts(findings)
    lines = [", ".join(f"{CATEGORY_TITLES[k].split(' (')[0].lower()}: {v}" for k, v in c.items() if v) or
             "no findings"]
    for f in findings:
        if f.category in ("confirmed_bug", "potential_bug", "performance_concern", "spec_ambiguity"):
            fixed = "" if f.repaired is None else (" [fixed by repair]" if f.repaired else " [not fixed]")
            lines.append(f"{f.id} {f.category} ({f.severity}): {f.call} -> expected {f.expected}, "
                         f"actual {f.actual}{fixed}")
    return lines


def to_json(state: RunState, findings: list[Finding]) -> str:
    return json.dumps(report(state, findings), indent=1)
