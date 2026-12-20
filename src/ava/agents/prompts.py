"""LLM-facing output schemas and prompt builders.

Arbitrary JSON values (arguments, expected outputs) travel as JSON *strings* (``args_json``,
``expected_json``) so the schemas stay strict-mode compatible; they are parsed and validated here.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Optional

from pydantic import BaseModel, PrivateAttr, ValidationError, model_validator

from ava.models import (CheckerOracle, ExactOracle, Phase, ProbeOracle, PropertyOracle, RaisesOracle, TaskSpec,
                        TestCase, TestInput, TestStatus)

# --------------------------------------------------------------------------- schemas


class SolveOut(BaseModel):
    code: str
    approach: str
    assumptions: list[str]
    complexity_time: str
    complexity_space: str


class GenTest(BaseModel):
    # The schema sent to models still requires every field (strict_schema drops defaults). The defaults only let a
    # reply that left out fields which may legitimately be empty still be used (a real Gemini reply omitted
    # property_name/property_param on one test, and the whole reply, good tests included, was thrown away).
    args_json: str
    kwargs_json: str = ""
    oracle_kind: Literal["exact", "raises", "property", "checker", "probe"]
    expected_json: str = ""
    exception: str = ""
    property_name: str = ""
    property_param: str = ""
    target: str = ""
    rationale: str = ""
    spec_reference: str = ""


class TestsOut(BaseModel):
    """Generated tests. One unusable test no longer discards the others: invalid items are dropped and listed in
    ``dropped`` (recorded with the call); only a reply with no usable test at all is invalid (and retried)."""

    __test__ = False
    tests: list[GenTest]
    _dropped: list[str] = PrivateAttr(default_factory=list)

    @model_validator(mode="wrap")
    @classmethod
    def _keep_valid_items(cls, data: Any, handler: Any) -> "TestsOut":
        dropped: list[str] = []
        if isinstance(data, dict) and isinstance(data.get("tests"), list) and data["tests"]:
            keep = []
            for i, item in enumerate(data["tests"], 1):
                try:
                    GenTest.model_validate(item)
                    keep.append(item)
                except ValidationError as e:
                    errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3])
                    dropped.append(f"test {i}: {errs}"[:300])
            if keep:
                data = {**data, "tests": keep}
        out = handler(data)
        out._dropped = dropped if out.tests else []
        return out

    @property
    def dropped(self) -> list[str]:
        return list(self._dropped)


class Verdict(BaseModel):
    test_label: str
    verdict: Literal["accepted", "rejected", "ambiguous"]
    confidence: Literal["low", "med", "high"]
    reasoning: str
    spec_reference: str
    question_for_user: str
    answer_options: list[str]


class AdjudicateOut(BaseModel):
    verdicts: list[Verdict]


class GroundedVerdict(Verdict):
    """Verdict that also says HOW the expected behaviour follows from the specification (bug-hunt mode).
    Defaults are the conservative reading: a reply without them counts as an inferred requirement."""

    requirement_basis: Literal["explicit", "derived", "inferred"] = "inferred"
    premises: list[str] = []
    derivation: str = ""


class GroundedAdjudicateOut(BaseModel):
    verdicts: list[GroundedVerdict]


class Investigation(BaseModel):
    probe_label: str
    resolution: Literal["test", "ambiguous", "unresolved"]
    oracle_kind: Literal["exact", "raises", "property", "checker", "none"]
    expected_json: str
    exception: str
    property_name: str
    property_param: str
    confidence: Literal["low", "med", "high"]
    reasoning: str
    spec_reference: str
    question_for_user: str
    answer_options: list[str]


class InvestigateOut(BaseModel):
    results: list[Investigation]


class CrossCheck(BaseModel):
    test_label: str
    determinable: bool
    expected_kind: Literal["exact", "raises", "valid", "invalid", "unknown"]
    expected_json: str
    exception: str
    reasoning: str
    spec_reference: str


class CrossCheckOut(BaseModel):
    results: list[CrossCheck]


class Conflict(BaseModel):
    test_label: str
    conflict: bool
    question: str
    options: list[str]
    spec_reference: str


class ConflictOut(BaseModel):
    conflicts: list[Conflict]


class RootCause(BaseModel):
    description: str
    fix: str
    failure_labels: list[str]


class SynthOut(BaseModel):
    decision: Literal["pick", "repair", "combine", "rewrite"]
    based_on: list[str]
    code: str
    explanation: str
    addressed_failures: list[str]
    root_causes: list[RootCause]


class RepairOut(BaseModel):
    changed: bool
    code: str
    explanation: str
    addressed_failures: list[str]
    root_causes: list[RootCause]


# --------------------------------------------------------------------------- conversion


def _loads(text: str, default: Any) -> Any:
    text = (text or "").strip()
    return default if text == "" else json.loads(text)


def spec_exception(spec: TaskSpec) -> Optional[str]:
    """The one exception type the specification's trusted tests expect, if they expect exactly one (else None)."""
    names = {t.oracle.exception for t in spec.trusted_tests if isinstance(t.oracle, RaisesOracle)}
    return names.pop() if len(names) == 1 else None


def build_oracle(kind: str, expected_json: str, exception: str, prop: str, param: str) -> Any:
    """Build an oracle from LLM fields. Raises ValueError on malformed content."""
    if kind == "exact":
        if not (expected_json or "").strip():
            raise ValueError("exact oracle without expected_json")
        return ExactOracle(value=json.loads(expected_json))
    if kind == "raises":
        if not exception.isidentifier():
            raise ValueError(f"invalid exception name {exception!r}")
        return RaisesOracle(exception=exception)
    if kind == "property":
        return PropertyOracle(name=prop, param=float(param) if (param or "").strip() else None)
    if kind == "checker":
        return CheckerOracle()
    if kind == "probe":
        return ProbeOracle()
    raise ValueError(f"unknown oracle kind {kind!r}")


def to_testcase(gt: GenTest, author: str, phase: Phase, target: str | None, spec_version: int,
                iteration: int, default_exception: Optional[str] = None) -> TestCase:
    """Convert one generated test. Malformed tests are kept, marked for deterministic rejection.
    ``default_exception``: for a "raises" test whose exception name was left blank, the one exception type the
    spec's trusted tests expect (see ``spec_exception``); the substitution is flagged on the test."""
    meta = dict(author=author, phase=phase, target_candidate=target, rationale=gt.rationale,
                spec_reference=gt.spec_reference, spec_version=spec_version, created_iteration=iteration)
    flags: list[str] = []
    if gt.oracle_kind == "raises" and not gt.exception.strip() and default_exception:
        gt = gt.model_copy(update={"exception": default_exception})
        flags.append(f"exception name was blank: used {default_exception}, the only exception the spec's "
                     "trusted tests expect")
    if flags:
        meta["flags"] = flags
    try:
        args = _loads(gt.args_json, [])
        kwargs = _loads(gt.kwargs_json, {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("args_json must be a JSON array and kwargs_json a JSON object")
        oracle = build_oracle(gt.oracle_kind, gt.expected_json, gt.exception, gt.property_name, gt.property_param)
        return TestCase(input=TestInput(args=args, kwargs=kwargs), oracle=oracle, **meta)
    except (ValueError, TypeError) as e:  # pydantic ValidationError is a ValueError
        raw = {"__malformed__": gt.model_dump()}
        flags = [*meta.pop("flags", []), f"malformed: {str(e)[:200]}"]  # type: ignore[misc]
        return TestCase(input=TestInput(args=[raw]), oracle=ProbeOracle(), status=TestStatus.PENDING,
                        flags=flags, **meta)


# --------------------------------------------------------------------------- rendering


def render_spec(spec: TaskSpec) -> str:
    """The specification as agents and adjudicators see it (trusted tests shown as examples)."""
    lines = [f"# Task: {spec.title} (spec version {spec.version})", "", f"Signature: `{spec.signature}`", "",
             spec.description.strip()]
    if spec.input_requirements:
        lines += ["", "## Input requirements", spec.input_requirements.strip()]
    if spec.output_requirements:
        lines += ["", "## Output requirements", spec.output_requirements.strip()]
    if spec.constraints:
        lines += ["", "## Constraints"] + [f"- {c}" for c in spec.constraints]
    if spec.performance and spec.performance.max_ms_per_call:
        lines += ["", f"## Performance\nEach call must finish within {spec.performance.max_ms_per_call} ms. "
                  f"{spec.performance.notes}"]
    if spec.float_tolerance:
        lines += ["", f"Floating point results are compared with tolerance {spec.float_tolerance}."]
    if spec.output_checker:
        lines += ["", "Several outputs may be acceptable for some inputs; a trusted checker decides acceptability "
                  "(use oracle_kind=\"checker\" for such tests instead of a single exact value)."]
    answered = [c for c in spec.clarifications if c.answer]
    if answered:
        lines += ["", "## Clarifications from the task author (binding)"]
        lines += [f"- Q: {c.question}\n  A: {c.answer}" for c in answered]
    if spec.trusted_tests:
        lines += ["", "## Examples (trusted requirements)"]
        for t in spec.trusted_tests:
            lines.append(f"- input args={json.dumps(t.input.args)} kwargs={json.dumps(t.input.kwargs)} -> "
                         f"{oracle_text(t.oracle)}")
    return "\n".join(lines)


def oracle_text(oracle: Any) -> str:
    if oracle.kind == "exact":
        return f"returns {json.dumps(oracle.value)}"
    if oracle.kind == "raises":
        return f"raises {oracle.exception}"
    if oracle.kind == "property":
        return f"property {oracle.name}" + (f" ({oracle.param})" if oracle.param is not None else "")
    if oracle.kind == "checker":
        return "output accepted by the trusted checker"
    return "probe (no expected value)"


TEST_FORMAT = """Test format (one object per test):
- args_json: JSON array of positional arguments; kwargs_json: JSON object ("{}" if none).
- Values are JSON. Use tagged forms where needed: {"__tuple__": [...]}, {"__set__": [...]}, {"__bytes_b64__": "..."}.
- oracle_kind:
  * "exact": expected_json is the exact expected return value (JSON).
  * "raises": exception is the exception class name, e.g. "ValueError" (subclasses also pass).
  * "property": property_name "no_mutation" (arguments must be unchanged) or "max_time_ms"
    (property_param = millisecond limit, only if the spec states a performance requirement).
  * "checker": the output must be accepted by the task's trusted checker (only if the spec has one).
  * "probe": you do NOT know the exact expected result; the input is run on every implementation to discover
    disagreements. Prefer a probe over guessing.
- Unused fields are "". rationale explains why the test matters; spec_reference QUOTES the clause it relies on.
- Only use inputs that the specification says are valid, unless the spec states what happens for invalid input."""


def solve_prompt(spec: TaskSpec) -> str:
    return (f"{render_spec(spec)}\n\nImplement `{spec.function_name}` in Python (standard library only). The "
            "code must define the function with exactly this name and signature; it must not read files, use "
            "the network, print, or run anything at import time. Return the full module source in `code`, "
            "plus your approach, the assumptions you made where the spec is silent, and time/space complexity.")


def blackbox_prompt(spec: TaskSpec, max_tests: Optional[int] = None) -> str:
    how_many = f"up to {max_tests}" if max_tests else "8-20"
    return (f"{render_spec(spec)}\n\nWrite {how_many} black-box tests for `{spec.function_name}` from the specification "
            "alone. Cover: normal cases, boundaries, empty input, duplicates, unusual-but-valid inputs, inputs "
            "the spec says are invalid (only with the behaviour the spec states), and performance if a "
            f"performance requirement is stated. Set target to \"\".\n\n{TEST_FORMAT}")


ATTACK_FOCUS = ("Spend your effort on finding inputs, not on explaining them: read the code for the requirement it "
                "most likely gets wrong, pick the inputs that break it, and stop. You do not need to trace every "
                "line or cover every clause. Keep each rationale to one sentence. ")


def attack_prompt(spec: TaskSpec, others: list[tuple[str, str]], verify: bool = False, hunt: bool = False,
                  max_tests: int = 10, focused: bool = False) -> str:
    """``focused`` (competitions): ask for fewer, cheaper-to-find tests instead of exhaustive tracing."""
    shown = "\n\n".join(f"## {label}\n```python\n{code}\n```" for label, code in others)
    what = ("the developer's implementation under review (the full module)" if hunt else
            "the CURRENT BEST implementation" if verify else "other agents' implementations")
    return (f"{render_spec(spec)}\n\nBelow is {what}. Write up to {max_tests} targeted tests that expose bugs in them, "
            "i.e. inputs where they violate the specification. Set target to the label (e.g. \"Candidate A\"). "
            "Each test needs a rationale and a spec_reference quote. If you suspect a problem but cannot derive "
            "the exact expected result from the spec, use a probe. " + (ATTACK_FOCUS if focused else "")
            + f"\n\n{shown}\n\n{TEST_FORMAT}")


def repair_own_prompt(spec: TaskSpec, code: str, failures: list[dict[str, Any]], reason: str) -> str:
    return (f"{render_spec(spec)}\n\n{reason}\n\nYour current implementation:\n```python\n{code}\n```\n\n"
            f"Accepted tests it currently fails (may be empty):\n{json.dumps(failures, indent=1)}\n\n"
            "If a change is needed, return the full corrected module in `code` with changed=true; otherwise "
            "changed=false and code=\"\". Only change behaviour the specification requires.")


def revise_prompt(spec: TaskSpec, code: str, failures: list[dict[str, Any]], regressions: list[dict[str, Any]],
                  round_: int) -> str:
    """Competition revision: the owner's own code + the VERIFIED failures against it (validated tests, executed in
    the sandbox). Never: other agents' code, who wrote the tests, or their rationale."""
    reg = ""
    if regressions:
        reg = ("\n\nYour previous revision was NOT adopted because it broke tests your current implementation "
               f"passes (keep these passing):\n{json.dumps(regressions, indent=1)}")
    return (f"{render_spec(spec)}\n\nCompetition round {round_}. Your current implementation:\n```python\n{code}\n```"
            f"\n\nVerified failures against it (each test was validated against the specification and executed "
            f"in a sandbox):\n{json.dumps(failures, indent=1)}{reg}\n\nRevise your implementation so these tests "
            "pass without breaking anything the specification requires. Return the full module in `code` with "
            "changed=true, or changed=false and code=\"\" if you are certain no change is needed. Explain what you "
            "changed; list the test labels you fixed in addressed_failures.")


def synth_prompt(spec: TaskSpec, candidates: list[tuple[str, str]], failures: list[dict[str, Any]],
                 passing: dict[str, int]) -> str:
    shown = "\n\n".join(f"## {label} (passes {passing.get(label, 0)} mandatory tests)\n```python\n{code}\n```"
                        for label, code in candidates)
    return (f"{render_spec(spec)}\n\nCandidates:\n\n{shown}\n\nFailing accepted/trusted tests (label, candidate, "
            f"input, expected, observed):\n{json.dumps(failures, indent=1)}\n\nProduce the best implementation. "
            "decision: pick | repair | combine | rewrite; based_on: candidate labels used; code: full module; "
            "explanation: why; addressed_failures: failure labels you expect to fix; root_causes: only when one "
            "fix addresses several failures (list their labels).")


def verify_repair_prompt(spec: TaskSpec, code: str, failures: list[dict[str, Any]]) -> str:
    return (f"{render_spec(spec)}\n\nCurrent best implementation:\n```python\n{code}\n```\n\nAccepted tests it "
            f"fails:\n{json.dumps(failures, indent=1)}\n\nReturn a repaired full module (changed=true) that fixes "
            "these failures without breaking behaviour the spec requires. List addressed failure labels; give "
            "root_causes only when one fix addresses several failures.")


GROUNDING = """
For every verdict also state how the expected result follows from the specification:
- requirement_basis "explicit": one clause states it directly; spec_reference quotes that clause word for word.
- requirement_basis "derived": it follows logically from several written clauses; premises lists each clause
  copied word for word from the specification, and derivation explains the steps from premises to result.
- requirement_basis "inferred": it relies on conventions, typical behaviour or assumptions the specification
  does not write down. Say so honestly; an inferred requirement is not wrong, but it is weaker evidence.
Never paraphrase inside spec_reference or premises: they are checked against the specification text."""


def adjudicate_prompt(spec: TaskSpec, items: list[dict[str, Any]], grounded: bool = False) -> str:
    return (f"{render_spec(spec)}\n\nJudge each proposed test below ONLY against the specification. For each: "
            "accepted (the spec establishes this expected result for this input), rejected (the spec contradicts "
            "it, or the input is outside the spec), or ambiguous (the spec does not settle it; then write "
            "question_for_user with 2-4 answer_options). Quote the clause in spec_reference. Use confidence "
            f"\"low\" when unsure.{GROUNDING if grounded else ''}\n\nTests:\n{json.dumps(items, indent=1)}")


def investigate_prompt(spec: TaskSpec, items: list[dict[str, Any]]) -> str:
    return (f"{render_spec(spec)}\n\nFor each probe input below, several implementations produced DIFFERENT outputs "
            "(labelled Output 1, 2, ...; disagreement does not mean any of them is wrong, and agreement would not "
            "mean they are right). From the SPECIFICATION alone, produce a proper test: resolution=\"test\" with "
            "oracle_kind exact (expected_json), raises (exception), property, or checker (when several outputs are "
            "acceptable — never pick one output as exact in that case). If the spec cannot settle it, "
            "resolution=\"ambiguous\" with a question_for_user and 2-4 answer_options, or \"unresolved\".\n\n"
            f"Probes:\n{json.dumps(items, indent=1)}")


def crosscheck_prompt(spec: TaskSpec, items: list[dict[str, Any]]) -> str:
    return (f"{render_spec(spec)}\n\nIndependent review. For each input below, derive from the specification ALONE "
            "what the function must do. For items with oracle shown, decide whether that expectation is valid "
            "(expected_kind valid/invalid). For items without an oracle, give expected_kind exact (expected_json) "
            "or raises (exception). If the specification does not determine the behaviour, set determinable=false "
            f"and expected_kind unknown.\n\nItems:\n{json.dumps(items, indent=1)}")


def conflict_prompt(spec: TaskSpec, items: list[dict[str, Any]]) -> str:
    return (f"{render_spec(spec)}\n\nThe examples below were written by the task author and are binding "
            "requirements. Check each against the written description. If an example appears to CONTRADICT the "
            "description, set conflict=true and write a question (with 2-4 options) asking the author which is "
            f"intended. Do not report mere under-specification.\n\nExamples:\n{json.dumps(items, indent=1)}")
