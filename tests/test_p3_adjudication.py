"""Phase 3: attack, layered adjudication, probes, dedup, clustering, scores, ranking, report."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ava import evaluation as E
from ava.adjudication import _adj_from, consolidate, similar
from ava.agents.prompts import Verdict
from ava.models import (Adjudication, ExactOracle, ExecResult, ExecStatus, Phase, RunStateName, TestCase,
                        TestInput, TestStatus, TestSuite, Trust)
from ava.report import markdown

from helpers import EXAMPLES, run, start, find_tests


@pytest.fixture(scope="module")
def pd_run(tmp_path_factory):
    orch, provider = start(EXAMPLES / "parse_duration", tmp_path_factory.mktemp("pd"))
    assert run(orch) == RunStateName.DONE
    return orch, provider


@pytest.fixture(scope="module")
def topk_run(tmp_path_factory):
    orch, provider = start(EXAMPLES / "top_k_frequent", tmp_path_factory.mktemp("tk"))
    assert run(orch) == RunStateName.DONE
    return orch, provider


@pytest.fixture(scope="module")
def merge_run(tmp_path_factory):
    orch, provider = start(EXAMPLES / "merge_intervals", tmp_path_factory.mktemp("mi"))
    assert run(orch) == RunStateName.DONE
    return orch, provider


def suite_ids(orch) -> set[str]:
    return {tid for s in orch.state.suite_versions for tid in s.test_ids}


# --------------------------------------------------------------------------- invalid tests


def test_invalid_generated_tests_are_rejected(pd_run, topk_run) -> None:
    st = pd_run[0].state
    (none_input,) = find_tests(st, args=[None])
    assert none_input.status == TestStatus.REJECTED and none_input.trust == Trust.DETERMINISTIC
    assert "input outside spec" in none_input.adjudication.reasoning
    (wrong_type,) = [t for t in find_tests(st, args=["1h"]) if t.oracle.kind == "exact"]
    assert wrong_type.status == TestStatus.REJECTED and "output type" in wrong_type.adjudication.reasoning
    (malformed,) = [t for t in st.tests if any(f.startswith("malformed") for f in t.flags)]
    assert malformed.status == TestStatus.REJECTED and malformed.trust == Trust.DETERMINISTIC
    (bad_math,) = find_tests(st, args=["90m"])
    assert bad_math.status == TestStatus.REJECTED and bad_math.trust == Trust.LLM_ADJUDICATED
    tk = topk_run[0].state
    (not_acceptable,) = find_tests(tk, args=[[1, 1, 2], 1])
    assert not_acceptable.status == TestStatus.REJECTED and "output_checker" in not_acceptable.adjudication.reasoning
    rejected = {t.id for t in st.tests + tk.tests if t.status == TestStatus.REJECTED}
    assert not rejected & (suite_ids(pd_run[0]) | suite_ids(topk_run[0]))
    # rejected tests are never executed
    assert not {r.test_id for r in st.results} & {none_input.id, malformed.id}


# --------------------------------------------------------------------------- shared bug / disputes


def test_shared_bug_is_disputed_then_accepted_with_flag(pd_run) -> None:
    orch = pd_run[0]
    (t,) = find_tests(orch.state, args=["30m1h"])
    assert t.status == TestStatus.ACCEPTED and t.trust == Trust.LLM_ADJUDICATED
    assert "disputed: failed every candidate" in t.flags and "possible shared bug" in t.flags
    assert [a.layer for a in t.adjudication_history][:2] == ["llm", "crosscheck"]
    idx = E.index_results(orch.state.results)
    assert idx[("builder-r0", t.id)].status != ExecStatus.PASSED
    assert idx[("skeptic-r0", t.id)].status != ExecStatus.PASSED
    assert idx[(orch.state.best_candidate_id, t.id)].status == ExecStatus.PASSED
    assert t.id in orch.state.suite.test_ids


def test_disputed_test_with_disagreeing_crosscheck_goes_to_user(merge_run, tmp_path: Path) -> None:
    st = merge_run[0].state
    (wrong,) = find_tests(st, args=[[[1, 2], [3, 4]]])
    assert wrong.status == TestStatus.UNRESOLVED and "disputed: failed every candidate" in wrong.flags
    assert wrong.id not in suite_ids(merge_run[0])
    # interactive: the same situation becomes a question for the user (run pauses)
    orch, _ = start(EXAMPLES / "merge_intervals", tmp_path, interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    (q,) = [q for q in orch.state.clarifications if wrong.id in q.affects_test_ids]
    assert "Independent reviews disagree" in q.question and len(q.options) >= 2


def test_crosscheck_never_shows_the_oracle_for_exact_tests(pd_run) -> None:
    reqs = [r for r in pd_run[1].requests if r.meta["stage"] == "crosscheck"]
    assert reqs
    for r in reqs:
        for item in r.meta["items"]:
            assert "oracle" not in item and "rationale" not in item


# --------------------------------------------------------------------------- several acceptable outputs


def test_several_acceptable_outputs_never_forced_into_exact(topk_run) -> None:
    orch = topk_run[0]
    st = orch.state
    accepted = [t for t in st.tests if t.status == TestStatus.ACCEPTED and not t.is_probe]
    assert accepted and all(t.oracle.kind != "exact" for t in accepted)
    (derived,) = [t for t in st.tests if t.phase == Phase.INVESTIGATION]
    assert derived.oracle.kind == "checker"  # the investigator proposed exact [9, 8]
    idx = E.index_results(st.results)
    assert idx[("skeptic-r0", derived.id)].status == ExecStatus.PASSED  # returns [7, 8]: also acceptable
    assert idx[("builder-r0", derived.id)].status == ExecStatus.PASSED


# --------------------------------------------------------------------------- probes


def test_probe_agreement_is_not_counted_as_correctness(pd_run) -> None:
    orch = pd_run[0]
    (probe,) = find_tests(orch.state, args=["100h"])
    assert probe.is_probe and probe.probe_outcome.startswith("unverified agreement")
    assert not probe.mandatory and probe.id not in suite_ids(orch)
    for ev in orch.state.evaluations:
        assert probe.id not in ev.passed
    assert "not evidence of correctness" in markdown(orch.state)


def test_probe_disagreement_triggers_investigation(pd_run) -> None:
    st = pd_run[0].state
    (probe,) = [t for t in find_tests(st, args=["0s"]) if t.is_probe]
    assert "investigated" in probe.probe_outcome
    derived = [t for t in st.tests if t.derived_from == probe.id]
    assert derived and derived[0].oracle == ExactOracle(value=0)
    inv = [r for r in pd_run[1].requests if r.meta["stage"] == "investigate"]
    text = inv[0].user
    assert "Output 1" in text and "builder" not in text and "skeptic" not in text


# --------------------------------------------------------------------------- trusted conflicts


def test_trusted_test_spec_conflict_becomes_question(tmp_path: Path) -> None:
    task = tmp_path / "task"
    shutil.copytree(EXAMPLES / "parse_duration", task)
    with open(task / "task.toml", "a") as f:
        f.write('\n[[trusted_tests]]\nargs = ["1m"]\nexpect = 1\n\n[[trusted_tests]]\nargs = [5]\nexpect = 5\n')
    (task / "mock" / "spec_conflict.json").write_text(json.dumps({
        "list_key": "conflicts", "label_key": "test_label",
        "default": {"conflict": False, "question": "", "options": [], "spec_reference": ""},
        "rules": [{"match": {"args": ["1m"]}, "reply": {
            "conflict": True, "question": "The example says '1m' is 1 second, but 'm' means minutes. Which is right?",
            "options": ["'m' means minutes", "The example is right"], "spec_reference": "\"m\" (minutes)"}}]}))
    orch, _ = start(task, tmp_path / "runs", interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    conflicts = [q for q in orch.state.clarifications if q.kind == "spec_conflict"]
    assert len(conflicts) == 2  # one from the LLM, one deterministic (input outside the validator)
    trusted = {t.input.args[0]: t for t in orch.state.spec.trusted_tests}
    assert trusted["1m"].trust == Trust.TRUSTED and trusted["1m"].status == TestStatus.ACCEPTED  # not overridden
    assert any(trusted["1m"].id in q.affects_test_ids for q in conflicts)


# --------------------------------------------------------------------------- adjudicator isolation


def test_adjudicator_never_sees_author_target_or_results(pd_run) -> None:
    orch, provider = pd_run
    reqs = [r for r in provider.requests if r.meta["stage"] == "adjudicate"]
    assert reqs
    cand_ids = [c.id for c in orch.state.candidates]
    for r in reqs:
        for item in r.meta["items"]:
            assert set(item) == {"label", "args", "kwargs", "oracle", "rationale", "spec_reference"}
        for word in [*cand_ids, "author", "target_candidate", "wrong_output", "unexpected_exception", '"passed"']:
            assert word not in r.user


def test_adjudication_batches_are_shuffled(pd_run) -> None:
    orch, provider = pd_run
    first = next(r for r in provider.requests if r.meta["stage"] == "adjudicate")
    order_seen = [json.dumps([i["args"], i["oracle"]]) for i in first.meta["items"]]
    created = [k for t in orch.state.tests
               if (k := json.dumps([t.input.args, t.oracle.model_dump()])) in order_seen]
    assert sorted(order_seen) == sorted(created) and order_seen != created


def test_low_confidence_counts_as_ambiguous() -> None:
    from ava.models import TaskSpec

    spec = TaskSpec(task_id="x", title="x", description="d", function_name="f", signature="def f(x)")
    v = Verdict(test_label="T1", verdict="accepted", confidence="low", reasoning="unsure", spec_reference="",
                question_for_user="?", answer_options=["a", "b"])
    assert _adj_from(v, "m", spec).verdict == "ambiguous"


def test_questions_consolidated_and_near_duplicates_merged(tmp_path: Path) -> None:
    orch, _ = start(EXAMPLES / "parse_duration", tmp_path, interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    qs = orch.state.clarifications
    empty = [q for q in qs if "empty string" in q.question]
    assert len(empty) == 1 and len(empty[0].affects_test_ids) == 2  # two tests, one merged question
    assert len(qs) == 3 and orch.state.mode["open_questions"] == [q.id for q in qs]
    assert similar("What should f return for the empty string?", "What should f return for an empty string?")


# --------------------------------------------------------------------------- evaluation (pure)


def _tc(arg, value, author="builder") -> TestCase:
    return TestCase(author=author, phase=Phase.BLACKBOX, input=TestInput(args=[arg]), oracle=ExactOracle(value=value))


def _res(cid, tid, status, msg="", exc=None) -> ExecResult:
    return ExecResult(candidate_id=cid, test_id=tid, status=status, message=msg, exception_type=exc)


def test_dedup_keeps_first_author_and_lists_co_discoverers() -> None:
    a, b, c = _tc(1, 2, "builder"), _tc(1, 2, "skeptic"), _tc(1, 3, "skeptic")
    existing: list[TestCase] = []
    existing += E.dedup(existing, [a])
    added = E.dedup(existing, [b, c])
    assert [t.id for t in added] == [c.id] and existing[0].author == "builder"
    assert existing[0].co_discoverers == ["skeptic"]


def test_cluster_key_normalizes_messages() -> None:
    r1 = _res("c", "t1", ExecStatus.WRONG_OUTPUT, "expected [[1, 10]]")
    r2 = _res("c", "t2", ExecStatus.WRONG_OUTPUT, "expected [[3, 4]]")
    r3 = _res("c", "t3", ExecStatus.UNEXPECTED_EXCEPTION, "bad 'x'", "KeyError")
    assert E.cluster_key(r1) == E.cluster_key(r2) != E.cluster_key(r3)


def _suite_and_idx():
    suite = TestSuite(version=1, spec_version=1, test_ids=["u1", "a1", "a2", "a3"])
    statuses = {
        "long": ["passed", "passed", "passed", "wrong_output"],
        "short": ["passed", "passed", "passed", "wrong_output"],
        "notrust": ["wrong_output", "passed", "passed", "passed"],
    }
    idx = E.index_results(_res(c, t, ExecStatus(s), "expected 1") for c, ss in statuses.items()
                          for t, s in zip(suite.test_ids, ss))
    return suite, idx


def test_ranking_order_and_incumbent_tie_break() -> None:
    suite, idx = _suite_and_idx()
    evals = [E.evaluate(c, suite, {"u1"}, idx) for c in ("long", "short", "notrust")]
    # passing all trusted outranks passing more accepted tests
    assert [e.candidate_id for e in E.rank(evals, None)] == ["long", "short", "notrust"]
    # exact tie: the incumbent is kept (code length is never considered: no code is even provided)
    assert E.rank(evals, "short")[0].candidate_id == "short"


def test_rank_and_regressions_refuse_mixed_versions() -> None:
    suite, idx = _suite_and_idx()
    a = E.evaluate("long", suite, {"u1"}, idx)
    b = E.evaluate("short", TestSuite(version=2, spec_version=1, test_ids=suite.test_ids), {"u1"}, idx)
    with pytest.raises(ValueError):
        E.rank([a, b], None)
    with pytest.raises(ValueError):
        E.regressions(a, b)
    c = E.evaluate("notrust", suite, {"u1"}, idx)
    assert E.regressions(c, a) == ["u1"]


def test_offense_credit_split_between_co_discoverers() -> None:
    from ava.models import Candidate

    t = _tc(1, 2, "builder")
    t.co_discoverers = ["optimizer"]
    t.status = TestStatus.ACCEPTED
    cands = [Candidate(id=f"{a}-r0", agent=a, round=0, spec_version=1, code="") for a in
             ("builder", "skeptic", "optimizer")]
    idx = E.index_results([_res("skeptic-r0", t.id, ExecStatus.WRONG_OUTPUT, "x"),
                           _res("builder-r0", t.id, ExecStatus.PASSED), _res("optimizer-r0", t.id, ExecStatus.PASSED)])
    scores = E.offense_defense([t], cands, idx, TestSuite(version=1, spec_version=1, test_ids=[t.id]))
    assert scores["builder"]["offense"] == 0.5 and scores["optimizer"]["offense"] == 0.5
    assert scores["skeptic"]["offense"] == 0 and scores["skeptic"]["defense"] == 0.0


def test_consolidate_conflicts_and_ambiguities_separately() -> None:
    t = _tc("", 0)
    t.adjudication = Adjudication(verdict="ambiguous", question_for_user="What for the empty string?",
                                  answer_options=["0", "raise"])
    out = consolidate([t], [], 1)
    assert out[0].id == "q1" and out[0].affects_test_ids == [t.id]


# --------------------------------------------------------------------------- report


def test_report_md_contents(pd_run) -> None:
    orch = pd_run[0]
    text = (orch.store.root / "report.md").read_text() if (orch.store.root / "report.md").exists() else markdown(orch.state)
    for needle in ["## Evaluation matrix", "**trusted**", "**deterministic**", "**llm_adjudicated**",
                   "## Failure clusters (heuristic; not a count of unique bugs)", "## Root causes",
                   "## Rejected / disputed / unresolved", "input outside spec", "## Synthesis decisions",
                   "## Rejected regressions", "informational only", "code --diff", "usage-reported",
                   "estimated/reserved", "evidence, not proof"]:
        assert needle in text, needle
    assert "correct." not in text.lower().replace("not proof of correctness.", "")


def test_questions_about_different_inputs_are_never_merged() -> None:
    # Regression (real run 2026-12-16): default questions for "0s", "1m1h" and others differ only in the
    # input, so text similarity merged them into one "0s" question offering another input's answer
    # ("Yes: returns 9639"), and the other inputs were only asked about in a second round.
    tests = [_tc("0s", 0), _tc("1m1h", 3660), _tc("2h41m", 9639), _tc("0s", 1, "skeptic")]
    for t in tests:
        t.adjudication = Adjudication(verdict="ambiguous")
    qs = consolidate(tests, [], 1)
    assert len(qs) == 3
    zero = next(q for q in qs if '"0s"' in q.question)
    assert zero.affects_test_ids == [tests[0].id, tests[3].id]
    assert not any("9639" in o for o in zero.options)
    assert "Yes: returns 0" in zero.options and "Yes: returns 1" in zero.options  # both proposals offered
    assert all(len({json.dumps(t.input.args) for t in tests if t.id in q.affects_test_ids}) == 1 for q in qs)
