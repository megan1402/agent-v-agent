"""Phase 5: synthesis, best tracking, re-evaluation, regression rejection, verification attack, repair loop,
budgets, and all three examples end-to-end with mocks."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ava import evaluation as E
from ava.models import Candidate, ExecResult, ExecStatus, RootCauseClaim, RunStateName
from ava.report import verdict_line
from ava.synthesis import confirm_root_causes

from helpers import EXAMPLES, cli, mock_config, run, start


@pytest.fixture(scope="module")
def merge_run(tmp_path_factory):
    orch, provider = start(EXAMPLES / "merge_intervals", tmp_path_factory.mktemp("mi"))
    assert run(orch) == RunStateName.DONE
    return orch, provider


@pytest.mark.parametrize("task", ["parse_duration", "merge_intervals", "top_k_frequent"])
def test_all_examples_complete_end_to_end_with_mocks(tmp_path: Path, task: str) -> None:
    proc = cli("run", f"examples/{task}", "--mock", "--unsafe-local", "--non-interactive", runs_dir=tmp_path)
    assert proc.returncode == 0, proc.stdout[-3000:]
    assert "DONE: best candidate" in proc.stdout and "evidence, not proof" in proc.stdout
    (run_dir,) = list(tmp_path.iterdir())
    for name in ("state.json", "report.md", "results.jsonl", "spec_v1.json", "suite_v1.json"):
        assert (run_dir / name).exists()
    assert list((run_dir / "candidates").glob("*.py")) and list((run_dir / "prompts").glob("*_solve_*.json"))
    prompt = json.loads(next((run_dir / "prompts").glob("*_solve_builder.json")).read_text())
    assert prompt["request"]["user"] and prompt["response"]  # full request + response recorded


def test_seeded_synthesized_regression_is_rejected(merge_run) -> None:
    st = merge_run[0].state
    (rej,) = [r for r in st.rejected_regressions if r.candidate_id == "synth-0"]
    assert rej.regressed_tests and "regression" in rej.reason
    no_mut = [t.id for t in st.all_tests() if t.oracle.kind == "property" and t.oracle.name == "no_mutation"]
    assert set(rej.regressed_tests) <= set(no_mut)
    best_changes = [e.message for e in st.events if e.message.startswith("best candidate:")]
    assert all("synth-0" not in m for m in best_changes)  # never promoted later by re-ranking
    assert st.best_candidate_id != "synth-0"


def test_new_suite_versions_re_evaluate_all_candidates(merge_run) -> None:
    st = merge_run[0].state
    assert len(st.suite_versions) >= 2
    for suite in st.suite_versions[1:]:
        evaluated = {e.candidate_id for e in st.evaluations if e.suite_version == suite.version}
        existing = {c.id for c in st.candidates if c.id in evaluated}
        assert evaluated == existing and len(evaluated) >= 3
    final = [e for e in st.evaluations if e.suite_version == st.suite.version]
    assert {e.candidate_id for e in final} == {c.id for c in st.candidates}
    assert len({(e.spec_version, e.suite_version) for e in final}) == 1
    # the verification attack changed the accepted tests and the re-evaluation changed the best
    assert any("best candidate: builder-r0 (suite v2)" in e.message for e in st.events)


def test_verification_attack_and_repair_loop(merge_run) -> None:
    orch, provider = merge_run
    st = orch.state
    stages = [r.meta["stage"] for r in provider.requests]
    assert stages.count("verify_attack") == 4  # 2 agents x 2 iterations
    assert any(t.phase.value == "verification" and t.status.value == "accepted" for t in st.tests)
    assert st.iteration == 1 and st.best_candidate_id == "repair-1"
    verify_reqs = [r for r in provider.requests if r.meta["stage"] == "verify_attack"]
    best_code = st.candidate("skeptic-r0").code
    assert best_code.strip() in verify_reqs[0].user  # the CURRENT BEST is attacked


def test_repair_loop_is_bounded_and_failures_are_listed(tmp_path: Path) -> None:
    fx = tmp_path / "fx"
    shutil.copytree(EXAMPLES / "merge_intervals" / "mock", fx)
    stubborn = (EXAMPLES / "merge_intervals" / "mock" / "skeptic_r0.py").read_text()
    (fx / "verify_repair.json").write_text(json.dumps({"response": {
        "changed": True, "code": stubborn + "\n# 'repaired'\n", "explanation": "no real fix",
        "addressed_failures": [], "root_causes": []}}))
    orch, provider = start(EXAMPLES / "merge_intervals", tmp_path / "runs", fixtures=fx)
    assert run(orch) == RunStateName.DONE_WITH_FAILURES
    st = orch.state
    assert st.iteration == 3 == orch.cfg.max_repair_iterations
    assert [r.meta["stage"] for r in provider.requests].count("verify_repair") == 3
    line = verdict_line(st)
    ev = next(e for e in st.evaluations if e.candidate_id == st.best_candidate_id and e.suite_version == st.suite.version)
    assert line.startswith("DONE_WITH_FAILURES") and ev.failed
    assert all(tid in line for tid in ev.failed)
    assert "correct" not in line.replace("correctness", "")


def test_budget_exhausted_keeps_best(tmp_path: Path) -> None:
    cfg = mock_config()
    for role in [*cfg.agents.values(), cfg.adjudicator]:
        role.max_tokens = 400  # small reservations, so only the synthesizer's is large
    cfg.synthesizer.max_tokens = 16000
    orch, _ = start(EXAMPLES / "parse_duration", tmp_path / "a", cfg=cfg)
    assert run(orch) == RunStateName.DONE
    at_synth = next(e.usage_usd for e in orch.state.events if e.message == "-> SYNTHESIZE")
    synth_reservation = 16000 * 5 / 1e6
    cfg2 = mock_config(max_cost_usd=at_synth + synth_reservation / 2)
    for role in [*cfg2.agents.values(), cfg2.adjudicator]:
        role.max_tokens = 400
    cfg2.synthesizer.max_tokens = 16000
    orch2, provider2 = start(EXAMPLES / "parse_duration", tmp_path / "b", cfg=cfg2)
    orch2.state.budget.max_cost_usd = cfg2.max_cost_usd
    assert run(orch2) == RunStateName.BUDGET_EXHAUSTED
    st = orch2.state
    assert st.best_candidate_id is not None  # the best so far is kept
    assert "synthesize" not in [r.meta["stage"] for r in provider2.requests]
    assert st.budget.usage_reported_usd <= cfg2.max_cost_usd
    assert verdict_line(st).startswith("BUDGET_EXHAUSTED")


def test_root_cause_confirmed_only_when_clusters_gone() -> None:
    def res(cid: str, tid: str, ok: bool) -> ExecResult:
        return ExecResult(candidate_id=cid, test_id=tid, status=ExecStatus.PASSED if ok else ExecStatus.WRONG_OUTPUT)

    claim = lambda keys, tids: RootCauseClaim(description="d", cluster_keys=keys, test_ids=tids)  # noqa: E731
    c = Candidate(id="new", agent="synthesizer", round=1, spec_version=1, code="",
                  root_causes=[claim(["a", "b"], ["t1", "t2"]), claim(["a"], ["t1"]), claim(["a", "b"], ["t1", "t3"])])
    idx = E.index_results([res("new", "t1", True), res("new", "t2", True), res("new", "t3", False)])
    confirm_root_causes(c, idx)
    assert [rc.confirmed for rc in c.root_causes] == [True, False, False]


def test_root_cause_reported_after_interactive_run(tmp_path: Path) -> None:
    orch, _ = start(EXAMPLES / "parse_duration", tmp_path, interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    for q in orch.state.clarifications:
        q.answer = q.options[0] if ("empty" in q.question or "uppercase" in q.question) else q.options[1]
    assert run(orch) == RunStateName.DONE
    synth = orch.state.candidate("synth-0")
    assert synth.root_causes and synth.root_causes[0].confirmed and len(synth.root_causes[0].cluster_keys) >= 2
