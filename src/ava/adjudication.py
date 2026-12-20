"""Layered test-validity judgement (section 6).

1. trusted user tests are requirements (conflicts with the description become questions);
2. deterministic checks (malformed, input_validator, declared output type) -> trust=deterministic;
3. LLM adjudicator: shuffled batches, never sees author / target / execution results;
4. probes: agreement = "unverified agreement"; disagreement -> investigation;
5. cross-check of accepted LLM tests that fail every candidate.
Validity is never decided by majority vote of the candidates.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import inspect
import json
import random
import re
from typing import Any, Optional

from ava.agents import prompts as P
from ava.agents.roles import system_prompt
from ava.execution.harness import decode_value
from ava.execution.judge import load_trusted_function, normalize, run_checker, values_equal
from ava.llm import LLM
from ava.models import (Adjudication, CheckerOracle, Clarification, Phase, TaskSpec, TestCase, TestStatus,
                        Trust)

# --------------------------------------------------------------------------- application helpers


def apply(test: TestCase, adj: Adjudication, trust: Optional[Trust] = None) -> None:
    """Record an adjudication on a test (history is kept)."""
    test.adjudication = adj
    test.adjudication_history.append(adj)
    test.status = TestStatus(adj.verdict)
    if trust is not None:
        test.trust = trust


def _det(verdict: str, reason: str, spec: TaskSpec, ref: str = "") -> Adjudication:
    return Adjudication(verdict=verdict, confidence="high", reasoning=reason, spec_reference=ref,
                        adjudicator_model="deterministic", layer="deterministic", spec_version=spec.version)


# --------------------------------------------------------------------------- signature / types


def _parsed_signature(spec: TaskSpec) -> ast.FunctionDef:
    mod = ast.parse(spec.signature.strip().rstrip(":") + ":\n    pass\n")
    fn = mod.body[0]
    if not isinstance(fn, ast.FunctionDef):
        raise ValueError("signature is not a function definition")
    return fn


def _bind(spec: TaskSpec, args: list[Any], kwargs: dict[str, Any]) -> Optional[inspect.BoundArguments]:
    """Bind ``args``/``kwargs`` to the declared signature (annotations and defaults ignored); None if they don't."""
    fn = copy.deepcopy(_parsed_signature(spec))
    fn.returns = None
    a = fn.args
    for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
        if arg is not None:
            arg.annotation = None
    a.defaults = [ast.Constant(None) for _ in a.defaults]
    a.kw_defaults = [None if d is None else ast.Constant(None) for d in a.kw_defaults]
    fn.decorator_list = []
    ns: dict[str, Any] = {}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), "<sig>", "exec"), ns)  # noqa: S102
    try:
        return inspect.signature(ns[fn.name]).bind(*args, **kwargs)
    except TypeError:
        return None


def arity_ok(spec: TaskSpec, args: list[Any], kwargs: dict[str, Any]) -> bool:
    """Can ``args``/``kwargs`` bind to the declared signature?"""
    return _bind(spec, args, kwargs) is not None


def param_type_mismatch(spec: TaskSpec, args: list[Any], kwargs: dict[str, Any]) -> Optional[str]:
    """The first parameter whose value does not fit its annotation (``*args``/``**kwargs``: every value), or
    None. Only meaningful for specs with ``enforce_param_types``."""
    bound = _bind(spec, args, kwargs)
    if bound is None:
        return None
    a = _parsed_signature(spec).args
    anns = {p.arg: p.annotation for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]}
    star = {p.arg: p.annotation for p in (a.vararg, a.kwarg) if p is not None}
    for name, value in bound.arguments.items():
        if name in star:
            values = value.values() if isinstance(value, dict) else value
            if not all(fits_type(v, star[name]) for v in values):
                return name
        elif not fits_type(value, anns.get(name)):
            return name
    return None


def fits_type(value: Any, ann: Optional[ast.expr]) -> bool:
    """Does a decoded value fit a return annotation? Unknown annotations are accepted."""
    if ann is None:
        return True
    if isinstance(ann, ast.Constant) and ann.value is None:
        return value is None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            return fits_type(value, ast.parse(ann.value, mode="eval").body)
        except SyntaxError:
            return True
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        return fits_type(value, ann.left) or fits_type(value, ann.right)
    name = ann.id if isinstance(ann, ast.Name) else ann.attr if isinstance(ann, ast.Attribute) else None
    if name is not None:
        simple = {"int": lambda v: isinstance(v, int) and not isinstance(v, bool),
                  "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
                  "str": lambda v: isinstance(v, str), "bool": lambda v: isinstance(v, bool),
                  "bytes": lambda v: isinstance(v, bytes), "None": lambda v: v is None,
                  "list": lambda v: isinstance(v, list), "dict": lambda v: isinstance(v, dict),
                  "tuple": lambda v: isinstance(v, tuple), "set": lambda v: isinstance(v, (set, frozenset))}
        return simple.get(name, lambda v: True)(value)
    if isinstance(ann, ast.Subscript):
        base = ann.value.id if isinstance(ann.value, ast.Name) else getattr(ann.value, "attr", "")
        params = ann.slice.elts if isinstance(ann.slice, ast.Tuple) else [ann.slice]
        if base in ("list", "List", "Sequence"):
            return isinstance(value, list) and all(fits_type(v, params[0]) for v in value)
        if base in ("set", "Set", "frozenset"):
            return isinstance(value, (set, frozenset)) and all(fits_type(v, params[0]) for v in value)
        if base in ("dict", "Dict", "Mapping"):
            return isinstance(value, dict) and len(params) == 2 and all(
                fits_type(k, params[0]) and fits_type(v, params[1]) for k, v in value.items())
        if base in ("tuple", "Tuple"):
            if not isinstance(value, tuple):
                return False
            if len(params) == 2 and isinstance(params[1], ast.Constant) and params[1].value is Ellipsis:
                return all(fits_type(v, params[0]) for v in value)
            return len(value) == len(params) and all(fits_type(v, p) for v, p in zip(value, params, strict=True))
        if base == "Optional":
            return value is None or fits_type(value, params[0])
        if base == "Union":
            return any(fits_type(value, p) for p in params)
    return True


# --------------------------------------------------------------------------- layer 2: deterministic


def prepare_generated(test: TestCase, spec: TaskSpec) -> TestCase:
    """If several outputs are acceptable (task has a checker), an exact oracle whose value the trusted checker
    accepts becomes a checker oracle: an output is never forced into one exact value."""
    if spec.output_checker and test.oracle.kind == "exact" and not test.flags:
        try:
            ok, _ = run_checker(spec, test, decode_value(test.oracle.value))
        except Exception:  # noqa: BLE001 - malformed expected value; deterministic layer rejects it
            return test
        if ok:
            data = test.model_dump(exclude={"id", "oracle"})
            data["flags"] = data["flags"] + ["exact oracle converted to checker: several outputs acceptable"]
            return TestCase(oracle=CheckerOracle(), **data)
    return test


def deterministic(test: TestCase, spec: TaskSpec) -> Optional[Adjudication]:
    """Rejection by trusted code/rules, or None if the test passes to the next layer."""
    if any(f.startswith("malformed") for f in test.flags):
        return _det("rejected", "malformed test: " + "; ".join(test.flags), spec)
    try:
        args, kwargs = decode_value(test.input.args), decode_value(test.input.kwargs)
    except (ValueError, TypeError) as e:
        return _det("rejected", f"malformed input value: {e}", spec)
    if not arity_ok(spec, args, kwargs):
        return _det("rejected", "malformed test: arguments do not match the signature", spec, spec.signature)
    if spec.enforce_param_types:
        bad = param_type_mismatch(spec, args, kwargs)
        if bad is not None:
            return _det("rejected", f"input outside spec: {bad} does not fit its declared type", spec,
                        spec.signature)
    if spec.input_validator:
        try:
            valid = load_trusted_function(spec.input_validator, "validator")({"args": args, "kwargs": kwargs})
        except Exception as e:  # noqa: BLE001 - a crash on odd input means it is outside the spec
            valid = False
            reason = f"input outside spec (validator raised {type(e).__name__})"
        else:
            reason = "input outside spec (rejected by the trusted input_validator)"
        if not valid:
            return _det("rejected", reason, spec, "input_validator")
    oracle = test.oracle
    if oracle.kind == "exact":
        try:
            value = decode_value(normalize(oracle.value))
        except (ValueError, TypeError) as e:
            return _det("rejected", f"malformed expected value: {e}", spec)
        if not fits_type(value, _parsed_signature(spec).returns):
            return _det("rejected", "expected value does not fit the declared output type", spec, spec.signature)
        if spec.output_checker:
            return _det("rejected", "expected value is not accepted by the trusted output_checker", spec,
                        "output_checker")
    if oracle.kind == "checker" and not spec.output_checker:
        return _det("rejected", "checker oracle but the task has no output_checker", spec)
    if oracle.kind == "property" and oracle.name == "max_time_ms":
        if not (spec.performance and spec.performance.max_ms_per_call):
            return _det("rejected", "max_time_ms test but the spec states no performance requirement", spec)
        if oracle.param is None or oracle.param < spec.performance.max_ms_per_call:
            return _det("rejected", "max_time_ms stricter than the spec's limit", spec)
    return None


# --------------------------------------------------------------------------- layer 3: LLM


def _item(label: str, t: TestCase, with_oracle: bool = True, with_rationale: bool = True) -> dict[str, Any]:
    """What the adjudicator sees: NEVER author, target or results."""
    d: dict[str, Any] = {"label": label, "args": t.input.args, "kwargs": t.input.kwargs}
    if with_oracle:
        d["oracle"] = t.oracle.model_dump()
    if with_rationale:
        d["rationale"] = t.rationale
        d["spec_reference"] = t.spec_reference
    return d


def _adj_from(v: Any, model: str, spec: TaskSpec, layer: str = "llm") -> Adjudication:
    verdict = v.verdict
    if v.confidence == "low" and verdict != "rejected":
        verdict = "ambiguous"  # low confidence counts as ambiguous
    return Adjudication(verdict=verdict, confidence=v.confidence, reasoning=v.reasoning,
                        spec_reference=v.spec_reference, question_for_user=v.question_for_user or None,
                        answer_options=v.answer_options[:4], adjudicator_model=model, layer=layer,
                        spec_version=spec.version, requirement_basis=getattr(v, "requirement_basis", ""),
                        premises=list(getattr(v, "premises", []))[:6], derivation=getattr(v, "derivation", ""))


async def llm_adjudicate(llm: LLM, spec: TaskSpec, tests: list[TestCase], batch_size: int,
                         seed: str, grounded: bool = False,
                         missing: Optional[dict[str, str]] = None) -> dict[str, Adjudication]:
    """Shuffled, batched adjudication. Tests without a verdict get 'unresolved' handling by the caller.
    ``grounded``: also ask how each expected result follows from the spec (explicit / derived / inferred).
    ``missing`` receives, for every test that got no verdict, why: the call failed (and how), or the reply left
    the test out."""
    order = list(tests)
    random.Random(seed).shuffle(order)
    model = llm.cfg.adjudicator.model
    out_model = P.GroundedAdjudicateOut if grounded else P.AdjudicateOut
    sys_p = system_prompt("adjudicator")
    batches = []
    for start in range(0, len(order), batch_size):
        batch = order[start:start + batch_size]
        labels = {f"T{i + 1}": t for i, t in enumerate(batch)}
        items = [_item(lbl, t) for lbl, t in labels.items()]
        batches.append((batch, labels, items, P.adjudicate_prompt(spec, items, grounded)))

    def one(b: tuple) -> Any:
        return llm.call("adjudicator", "adjudicate", sys_p, b[3], out_model,
                        meta={"spec_version": spec.version, "items": b[2]})

    # Batches are independent: run them concurrently (bounded by run.concurrency) when the budget can hold them
    # all at once; otherwise one by one, as before. Results are merged in batch order either way.
    costs = [llm.worst_case_usd("adjudicator", sys_p, b[3], out_model) for b in batches]
    if len(batches) > 1 and llm.affords_parallel(costs):
        tasks = [asyncio.ensure_future(one(b)) for b in batches]
        try:
            replies = list(await asyncio.gather(*tasks))
        except BaseException:  # no orphaned call keeps spending after another one failed (e.g. budget)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    else:
        replies = [await one(b) for b in batches]
    out: dict[str, Adjudication] = {}
    for (batch, labels, _items, _prompt), (res, call_usage) in zip(batches, replies, strict=True):
        if res is None:
            for t in batch:
                if missing is not None:
                    missing[t.id] = f"adjudication call failed: {call_usage.failure or 'no valid reply'}"
            continue
        for v in res.verdicts:
            t = labels.get(v.test_label)
            if t is not None and t.id not in out:
                out[t.id] = _adj_from(v, model, spec)
        for t in batch:
            if t.id not in out and missing is not None:
                missing[t.id] = "the adjudicator's reply left this test out"
    return out


# --------------------------------------------------------------------------- layer 4: probes


async def investigate(llm: LLM, spec: TaskSpec, probes: list[tuple[TestCase, list[str]]],
                      iteration: int) -> list[tuple[TestCase, Optional[TestCase], Adjudication]]:
    """For probes with disagreeing outputs: derive a proper test from the spec, or a question."""
    if not probes:
        return []
    labels = {f"P{i + 1}": (p, outs) for i, (p, outs) in enumerate(probes)}
    items = [{"label": lbl, "args": p.input.args, "kwargs": p.input.kwargs,
              "outputs": [f"Output {j + 1}: {o}" for j, o in enumerate(sorted(outs))]}
             for lbl, (p, outs) in labels.items()]
    res, _ = await llm.call("adjudicator", "investigate", system_prompt("adjudicator"),
                            P.investigate_prompt(spec, items), P.InvestigateOut,
                            meta={"spec_version": spec.version, "items": items})
    model = llm.cfg.adjudicator.model
    answered = {r.probe_label: r for r in (res.results if res else [])}
    out = []
    for lbl, (probe, _outs) in labels.items():
        r = answered.get(lbl)
        if r is None:
            out.append((probe, None, Adjudication(verdict="ambiguous", confidence="low", reasoning="no investigation "
                        "result", adjudicator_model=model, layer="investigation", spec_version=spec.version)))
            continue
        base = dict(confidence=r.confidence, reasoning=r.reasoning, spec_reference=r.spec_reference,
                    adjudicator_model=model, layer="investigation", spec_version=spec.version)
        if r.resolution == "test" and r.oracle_kind != "none":
            try:
                oracle = P.build_oracle(r.oracle_kind, r.expected_json, r.exception, r.property_name,
                                        r.property_param)
            except (ValueError, TypeError) as e:
                out.append((probe, None, Adjudication(verdict="ambiguous", **{**base, "reasoning": f"investigation "
                            f"produced a malformed oracle: {e}"})))
                continue
            derived = TestCase(author="adjudicator", phase=Phase.INVESTIGATION, input=probe.input, oracle=oracle,
                               rationale=r.reasoning, spec_reference=r.spec_reference, derived_from=probe.id,
                               spec_version=spec.version, created_iteration=iteration)
            verdict = "ambiguous" if r.confidence == "low" else "accepted"
            out.append((probe, derived, Adjudication(verdict=verdict, question_for_user=r.question_for_user or None,
                                                     answer_options=r.answer_options[:4], **base)))
        else:
            verdict = "ambiguous" if r.resolution == "ambiguous" else "rejected"
            out.append((probe, None, Adjudication(verdict=verdict, question_for_user=r.question_for_user or None,
                                                  answer_options=r.answer_options[:4], **base)))
    return out


# --------------------------------------------------------------------------- layer 5: cross-check


def _agrees(t: TestCase, c: Any, spec: TaskSpec) -> bool:
    if not c.determinable:
        return False
    o = t.oracle
    if o.kind == "exact" and c.expected_kind == "exact":
        try:
            return values_equal(normalize(o.value), normalize(json.loads(c.expected_json)), spec.float_tolerance)
        except (ValueError, TypeError):
            return False
    if o.kind == "raises" and c.expected_kind == "raises":
        return c.exception.strip() == o.exception
    if o.kind in ("property", "checker"):
        return c.expected_kind == "valid"
    return False


async def crosscheck(llm: LLM, spec: TaskSpec, tests: list[TestCase]) -> dict[str, tuple[bool, Adjudication]]:
    """Second, independent adjudication with a different framing: derive the behaviour WITHOUT seeing the oracle
    (exact/raises) and compare. Returns test id -> (agrees, adjudication)."""
    if not tests:
        return {}
    labels = {f"X{i + 1}": t for i, t in enumerate(tests)}
    items = [_item(lbl, t, with_oracle=t.oracle.kind not in ("exact", "raises"), with_rationale=False)
             for lbl, t in labels.items()]
    res, _ = await llm.call("adjudicator", "crosscheck", system_prompt("adjudicator"),
                            P.crosscheck_prompt(spec, items), P.CrossCheckOut,
                            meta={"spec_version": spec.version, "items": items})
    got = {r.test_label: r for r in (res.results if res else [])}
    model = llm.cfg.adjudicator.model
    out: dict[str, tuple[bool, Adjudication]] = {}
    for lbl, t in labels.items():
        c = got.get(lbl)
        if c is None:
            out[t.id] = (False, Adjudication(verdict="ambiguous", confidence="low", reasoning="cross-check returned "
                         "no result", adjudicator_model=model, layer="crosscheck", spec_version=spec.version))
            continue
        agree = _agrees(t, c, spec)
        derived = c.exception if c.expected_kind == "raises" else c.expected_json or c.expected_kind
        adj = Adjudication(
            verdict="accepted" if agree else "ambiguous", confidence="med", reasoning=c.reasoning,
            spec_reference=c.spec_reference, adjudicator_model=model, layer="crosscheck", spec_version=spec.version,
            question_for_user=None if agree else (
                f"Independent reviews disagree for input args={json.dumps(t.input.args)}: one expects "
                f"{P.oracle_text(t.oracle)}, the other derived {c.expected_kind} {derived}. Which is required?"),
            answer_options=[] if agree else [P.oracle_text(t.oracle), f"{c.expected_kind} {derived}"[:120],
                                             "The specification does not determine this; drop the test"])
        out[t.id] = (agree, adj)
    return out


# --------------------------------------------------------------------------- layer 1: trusted conflicts


async def spec_conflicts(llm: LLM, spec: TaskSpec) -> list[Clarification]:
    """Trusted tests are never overridden; apparent contradictions become spec-conflict questions."""
    questions: list[Clarification] = []
    opts = ["The example is correct (update the description)",
            "The description is correct (the example is wrong and should be dropped)"]
    for t in spec.trusted_tests:
        adj = deterministic(t, spec)
        if adj is not None:
            questions.append(Clarification(
                id="", kind="spec_conflict", options=opts, affects_test_ids=[t.id], spec_version_from=spec.version,
                question=f"The trusted example args={json.dumps(t.input.args)} -> {P.oracle_text(t.oracle)} fails "
                         f"a deterministic check ({adj.reasoning}). Which is intended?"))
    if not spec.trusted_tests:
        return questions
    labels = {f"E{i + 1}": t for i, t in enumerate(spec.trusted_tests)}
    items = [_item(lbl, t, with_rationale=False) for lbl, t in labels.items()]
    res, _ = await llm.call("adjudicator", "spec_conflict", system_prompt("adjudicator"),
                            P.conflict_prompt(spec, items), P.ConflictOut,
                            meta={"spec_version": spec.version, "items": items})
    for c in (res.conflicts if res else []):
        t = labels.get(c.test_label)
        if t is not None and c.conflict:
            questions.append(Clarification(id="", kind="spec_conflict", question=c.question,
                                           options=(c.options or opts)[:4], affects_test_ids=[t.id],
                                           spec_version_from=spec.version))
    return questions


# --------------------------------------------------------------------------- questions


def _tokens(q: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_']+", q.lower()))


def similar(a: str, b: str, threshold: float = 0.6) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= threshold


def consolidate(ambiguous: list[TestCase], conflicts: list[Clarification], spec_version: int) -> list[Clarification]:
    """ONE batch of questions. Ambiguous tests are merged only when they share the exact same input (questions
    about different inputs look alike textually, so text similarity would wrongly merge them); spec conflicts
    are merged by text similarity."""
    merged: list[Clarification] = []
    for c in conflicts:
        twin = next((m for m in merged if similar(m.question, c.question)), None)
        if twin is None:
            merged.append(c.model_copy(deep=True))
        else:
            twin.affects_test_ids += [i for i in c.affects_test_ids if i not in twin.affects_test_ids]
    by_input: dict[str, Clarification] = {}
    for t in ambiguous:
        key = json.dumps([t.input.args, t.input.kwargs], sort_keys=True, default=repr)
        adj = t.adjudication
        opts = (adj.answer_options if adj and adj.answer_options else
                [f"Yes: {P.oracle_text(t.oracle)}", "No, something else", "Unspecified: drop such tests"])
        twin = by_input.get(key)
        if twin is None:
            q = (adj.question_for_user if adj else None) or (
                f"What should happen for input args={json.dumps(t.input.args)}? A proposed test expects "
                f"{P.oracle_text(t.oracle)}.")
            twin = by_input[key] = Clarification(id="", question=q, options=opts[:4], affects_test_ids=[t.id],
                                                 spec_version_from=spec_version)
            merged.append(twin)
            continue
        if t.id not in twin.affects_test_ids:
            twin.affects_test_ids.append(t.id)
        for o in [f"Yes: {P.oracle_text(t.oracle)}", *opts]:
            if len(twin.options) < 4 and all(not similar(o, x, 0.8) for x in twin.options):
                twin.options.append(o)
    for i, c in enumerate(merged, 1):
        c.id = f"q{i}"
    return merged
