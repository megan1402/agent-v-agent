"""Phase 1 of the refocused plan: the iterative competition (ava compete), mock models only.

The demo scenario (examples/compete_demo, see scripts/make_compete_fixtures.py): three agents write different buggy
implementations, attack each other's CURRENT versions, revise their own code from verified failures, and are attacked
again after revising. Every bug in it is genuine and every verdict comes from execution in the sandbox."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ava.budget import Budget, BudgetExceeded
from ava.compete import CompeteStages, apply_model_overrides, history_markdown, new_compete_state, winner_key
from ava.config import load_config
from ava.models import BudgetState, Evaluation, RankingKey, RunStateName as S
from ava.stages import FatalRunError
from ava.tasks import load_task

from helpers import EXAMPLES, cli, mock_config, run, start_compete

DEMO = EXAMPLES / "compete_demo"


def comp_of(orch):
    return orch.state.mode["competition"]


def rnd(orch, n):
    return comp_of(orch)["rounds"][n - 1]


def requests(provider, stage, agent=None):
    return [r for r in provider.requests if r.meta.get("stage") == stage
            and (agent is None or r.meta.get("agent") == agent)]


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    orch, provider = start_compete(DEMO, tmp_path_factory.mktemp("compete"))
    final = run(orch)
    return orch, provider, final


# --------------------------------------------------------------------------- the full scenario


def test_agents_start_with_different_implementations(demo) -> None:
    st = demo[0].state
    r0 = {c.agent: c.code for c in st.candidates if c.origin == "solve"}
    assert set(r0) == {"builder", "skeptic", "optimizer"} and len(set(r0.values())) == 3


def test_round_one_attacks_find_a_genuine_bug_in_each_implementation(demo) -> None:
    orch = demo[0]
    fails = rnd(orch, 1)["failures"]
    tests = {t.id: t for t in orch.state.all_tests()}
    assert {cid: [tests[t].input.args for t in ts] for cid, ts in fails.items()} == {
        "builder-r0": [[[[1, 10], [2, 3]]]],        # containment: overwrote the larger end
        "skeptic-r0": [[[[1, 3], [2, 6]]]],         # mutated the caller's intervals
        "optimizer-r0": [[[[1, 5], [1, 2]]]],       # dropped one of two intervals with the same start
    }
    # every failing test went through validation: accepted by the (blinded) adjudicator, not by its author
    for ts in fails.values():
        assert all(tests[t].status.value == "accepted" and tests[t].adjudication.layer == "llm" for t in ts)


def test_invalid_attacks_are_rejected_and_never_count(demo) -> None:
    orch = demo[0]
    tests = {t.id: t for t in orch.state.tests}
    rejected = {tid: tests[tid] for tid in rnd(orch, 1)["attacks"]["builder"]["new_test_ids"]
                if tests[tid].status.value == "rejected"}
    layers = sorted(t.adjudication.layer for t in rejected.values())
    assert layers == ["deterministic", "llm"]  # input validator; adjudicator ([1,2],[3,4] do not overlap)
    assert not set(rejected) & set(orch.state.suite.test_ids)


def test_each_agent_revises_only_its_own_code_and_versions_are_kept(demo) -> None:
    st = demo[0].state
    ids = sorted(c.id for c in st.candidates)
    assert ids == sorted(["builder-r0", "builder-r1", "skeptic-r0", "skeptic-r1", "skeptic-r2",
                          "optimizer-r0", "optimizer-r1", "optimizer-r2"])
    for c in st.candidates:
        if c.origin == "revise":
            assert c.agent == c.id.split("-")[0] and st.candidate(c.parent_ids[0]).agent == c.agent
    assert all((demo[0].store.root / "candidates" / f"{cid}.py").is_file() for cid in ids)


def test_a_revision_that_breaks_passing_tests_is_rejected_and_the_owner_is_told(demo) -> None:
    orch, provider = demo[0], demo[1]
    rv = rnd(orch, 1)["revisions"]["skeptic"]
    assert rv["to"] == "skeptic-r1" and rv["adopted"] is False and len(rv["fixed"]) == 1 and len(rv["regressed"]) == 3
    assert rnd(orch, 2)["scores"]["skeptic"]["version"] == "skeptic-r0"  # the parent stayed current
    second = requests(provider, "revise", "skeptic")[1].user
    assert "was NOT adopted" in second and "[[1, 4], [4, 5]]" in second  # the touching test it broke


def test_later_rounds_attack_the_updated_versions(demo) -> None:
    orch = demo[0]
    assert rnd(orch, 2)["attacks"]["builder"]["targets"] == {"Candidate A": "skeptic-r0", "Candidate B": "optimizer-r1"}
    assert rnd(orch, 3)["attacks"]["skeptic"]["targets"] == {"Candidate A": "builder-r1", "Candidate B": "optimizer-r2"}
    # optimizer's FIRST revision introduced a bug that a round-2 attack found; its second one a bug found in round 3
    tests = {t.id: t for t in orch.state.all_tests()}
    assert [tests[t].input.args for t in rnd(orch, 2)["failures"]["optimizer-r1"]] == [[[[1, 2], [3, 4]]]]
    assert [tests[t].input.args for t in rnd(orch, 3)["failures"]["optimizer-r2"]] == [[[[-10, -8], [-5, -3]]]]
    assert rnd(orch, 3)["new_verified_failures"] == rnd(orch, 3)["failures"]["optimizer-r2"]


def test_the_suite_is_cumulative_and_old_versions_are_not_rerun(demo) -> None:
    st = demo[0].state
    later = set(rnd(demo[0], 3)["attacks"]["builder"]["new_test_ids"])
    ran = {(r.candidate_id, r.test_id) for r in st.results}
    assert all(("builder-r1", t) in ran for t in st.suite.test_ids)  # the current version ran everything
    assert not any(("builder-r0", t) in ran for t in later)            # the old one is not re-executed
    assert set(rnd(demo[0], 1)["failures"]["builder-r0"]) <= set(st.suite.test_ids)  # round-1 tests stay


def test_attacks_are_deduplicated_across_rounds_and_attackers(demo) -> None:
    orch = demo[0]
    assert rnd(orch, 1)["attacks"]["optimizer"]["duplicates"] == 1     # same test skeptic proposed
    assert rnd(orch, 2)["attacks"]["builder"]["duplicates"] == 1       # its own round-1 test again
    assert rnd(orch, 3)["attacks"]["optimizer"]["duplicates"] == 1
    containment = next(t for t in orch.state.tests if t.input.args == [[[1, 10], [2, 3]]])
    assert containment.author == "skeptic" and containment.co_discoverers == ["optimizer"]


def test_revision_prompts_hold_only_verified_failures_against_the_owners_code(demo) -> None:
    provider = demo[1]
    user = requests(provider, "revise", "builder")[0].user
    assert "returned [[1, 3]]" in user and "merged[-1][1] = end" in user  # observed output + its own code
    for leak in ("skeptic", "optimizer", "Candidate", "overwrites the end", "ends = {}", "result.append"):
        assert leak not in user  # no attacker identity, rationale or other code


def test_equal_opportunity_same_prompts_and_limits(demo) -> None:
    provider = demo[1]
    for stage in ("solve", "blackbox", "attack", "revise"):
        rs = [r for r in provider.requests if r.meta.get("stage") == stage]
        assert len({r.system for r in rs}) == 1, stage  # one neutral competitor prompt, no role flavour
        assert len({r.max_tokens for r in rs}) == 1, stage
    assert "Skeptic" not in requests(provider, "attack", "skeptic")[0].system
    per_round = [sorted(r.meta["agent"] for r in requests(provider, "attack") if r.meta["iteration"] == i)
                 for i in (1, 2, 3)]
    assert per_round == [["builder", "optimizer", "skeptic"]] * 3


def test_winner_is_chosen_by_verified_results_with_reasons(demo) -> None:
    orch, _, final = demo
    w = comp_of(orch)["winner"]
    assert final == S.DONE and orch.state.best_candidate_id == w["version"] == "builder-r1"
    assert [r["version"] for r in w["ranking"]] == ["builder-r1", "skeptic-r2", "optimizer-r2"]
    assert "fewer regressions" in w["reason"] and w["selected_by"].startswith("execution results only")
    assert comp_of(orch)["stop"]["reason"] == "max_rounds"
    assert "not proof of correctness" in orch.state.final_message
    assert not requests(demo[1], "synthesize")  # no synthesizer in a competition


def test_usage_is_recorded_per_round_and_phase(demo) -> None:
    orch = demo[0]
    r1 = rnd(orch, 1)
    assert set(r1["usage"]) == {"generate+attack", "revise"}
    builder = r1["usage"]["revise"]["builder"]
    assert builder["calls"] == 1 and builder["tokens_in"] > 0 and builder["tokens_out"] > 0 and builder["usd"] > 0
    assert r1["test_runs"]["generate+attack"] > 0 and r1["sandbox_ms"]["generate+attack"] > 0
    total = sum(v["usd"] for rec in comp_of(orch)["rounds"] for ph in rec["usage"].values() for v in ph.values())
    assert total == pytest.approx(orch.state.budget.usage_reported_usd, abs=1e-6)


def test_history_shows_versions_attacks_failures_revisions_and_winner(demo) -> None:
    text = "\n".join(history_markdown(demo[0].state, code=True))
    for want in ("### Round 3", "builder-r0 fails", "observed: returned [[1, 3]]", "rejected: breaks 3 test(s)",
                 "agent's explanation", "```diff", "+            result.append(list(iv))", "**Winner: builder-r1**",
                 "| 2 | skeptic | skeptic-r2 |", "homogeneous", "regression policy **reject**"):
        assert want in text, want


# --------------------------------------------------------------------------- settings and stopping


def test_regression_policy_accept_adopts_the_breaking_revision(tmp_path) -> None:
    cfg = mock_config()
    cfg.competition.regression_policy = "accept"
    orch, _ = start_compete(DEMO, tmp_path, cfg)
    assert run(orch) == S.DONE
    rv = rnd(orch, 1)["revisions"]["skeptic"]
    assert rv["adopted"] is True and "policy: accept" in rv["decision"]
    assert rnd(orch, 2)["scores"]["skeptic"]["version"] == "skeptic-r1"
    assert len(rnd(orch, 2)["failures"]["skeptic-r1"]) == 3  # its regressions are now verified failures


def test_one_round_only_attacks_and_never_revises(tmp_path) -> None:
    cfg = mock_config()
    cfg.competition.max_rounds = 1
    orch, provider = start_compete(DEMO, tmp_path, cfg)
    assert run(orch) == S.DONE_WITH_FAILURES
    assert comp_of(orch)["stop"]["reason"] == "max_rounds" and not requests(provider, "revise")


def test_convergence_is_reported_as_evidence_not_proof(tmp_path) -> None:
    orch, _ = start_compete(DEMO, tmp_path, agents=("builder", "skeptic"))
    assert run(orch) == S.DONE
    stop = comp_of(orch)["stop"]
    assert stop["reason"] == "converged" and stop["after_round"] == 3
    assert "not proof of correctness" in stop["detail"]


def stop_reason(rounds, progress, evals_failing, r, max_rounds=5, patience=2, revise_failed=None):
    fake = SimpleNamespace(comp={"settings": {"max_rounds": max_rounds, "patience": patience}, "round": r,
                                 "rounds": rounds, "progress": progress, "current": {"a": "a-r0"},
                                 "revise_failed": revise_failed or [[] for _ in progress]})
    fake._no_evidence = lambda rec: CompeteStages._no_evidence(fake, rec)
    ev = Evaluation(candidate_id="a-r0", suite_version=1, spec_version=1, failed=evals_failing,
                    ranking=RankingKey(passes_all_trusted=True, passes_all_accepted=not evals_failing,
                                       accepted_passed=1, failure_clusters=len(evals_failing)))
    return CompeteStages._stop_reason(fake, {"a-r0": ev}, rounds[-1])


def test_stall_and_no_progress_rules() -> None:
    quiet = {"revisions": {"a": {"adopted": False}}, "new_verified_failures": []}
    assert stop_reason([quiet, quiet], [False], ["t1"], 2) == "stalled"
    busy = {"revisions": {"a": {"adopted": True}}, "new_verified_failures": ["t2"]}
    assert stop_reason([busy, busy], [False, False], ["t1"], 3) == "no_improvement"
    assert stop_reason([busy, busy], [True, False], ["t1"], 3) is None
    assert stop_reason([busy, busy], [True, True], ["t1"], 5, max_rounds=5) == "max_rounds"
    assert stop_reason([busy], [], [], 1) == "converged"


def test_incomplete_rounds_never_count_as_converged_or_stalled() -> None:
    # smoke run 20261218-180523: 2 of 3 attacks failed and 15 tests got no verdict, yet "converged" was declared
    partial = {"revisions": {}, "new_verified_failures": [], "no_verdict": {"t9": "no verdict: call failed"},
               "attacks": {"a": {"ok": True, "new_test_ids": ["t8"]}, "b": {"ok": False}},
               "incomplete": ["b's attack call failed: truncated"]}
    assert stop_reason([partial], [], [], 1) is None              # not converged: continue
    assert stop_reason([partial], [], [], 1, max_rounds=1) == "max_rounds"
    quiet = {"revisions": {"a": {"adopted": False}}, "new_verified_failures": []}
    assert stop_reason([quiet, partial], [False], [], 2) is None  # not stalled either
    # a revision phase whose calls failed is not "no improvement"
    busy = {"revisions": {}, "new_verified_failures": ["t2"]}
    assert stop_reason([busy, busy], [False, False], ["t1"], 3, revise_failed=[["a"], []]) is None
    # no usable evidence at all: an infrastructure stop, not convergence
    dead = {"revisions": {}, "new_verified_failures": [], "attacks": {"a": {"ok": False}, "b": {"ok": False}},
            "incomplete": ["..."]}
    assert stop_reason([dead], [], [], 1) == "infrastructure"
    unjudged = {"revisions": {}, "new_verified_failures": [], "incomplete": ["..."],
                "attacks": {"a": {"ok": True, "new_test_ids": ["t1", "t2"]}},
                "no_verdict": {"t1": "no verdict: x", "t2": "no verdict: x"}}
    assert stop_reason([unjudged], [], [], 1) == "infrastructure"


def test_an_unaffordable_round_stops_for_everyone(tmp_path) -> None:
    cfg = mock_config()
    cfg.competition.est_input_tokens = 200_000  # a worst-case turn no longer fits an agent's equal share
    orch, provider = start_compete(DEMO, tmp_path, cfg)
    assert run(orch) == S.DONE_WITH_FAILURES
    assert comp_of(orch)["stop"]["reason"] == "agent_share" and not requests(provider, "revise")
    cfg = mock_config()
    cfg.competition.est_input_tokens, cfg.competition.agent_share = 200_000, 0.95
    orch, _ = start_compete(DEMO, tmp_path, cfg)
    run(orch)
    assert comp_of(orch)["stop"]["reason"] == "spend_limit"


def test_per_agent_cap_is_a_hard_limit(tmp_path) -> None:
    b = Budget(BudgetState(max_cost_usd=1.0, max_total_tokens=10**7, agent_caps_usd={"a": 0.1}),
               mock_config().prices)
    b.reserve("mock", 1000, 10_000, "solve", "a")  # $0.051
    with pytest.raises(BudgetExceeded, match="equal share"):
        b.reserve("mock", 1000, 10_000, "attack", "a")
    b.reserve("mock", 1000, 10_000, "adjudicate", "adjudicator")  # uncapped role
    cfg = mock_config()
    cfg.competition.agent_share = 0.05  # cap $0.033: below one call's worst case, so the first call is refused
    orch, _ = start_compete(DEMO, tmp_path, cfg)
    assert run(orch) == S.BUDGET_EXHAUSTED and "equal share" in orch.state.final_message


# --------------------------------------------------------------------------- homogeneous / heterogeneous


def test_homogeneous_and_heterogeneous_setups() -> None:
    spec = load_task(DEMO)
    cfg = load_config(env={})  # real config: no call is made here
    cfg.agents["skeptic"].model, cfg.agents["skeptic"].provider = "gemini-3.8-flash", "gemini"
    het = new_compete_state("r", spec, DEMO, cfg, ["builder", "skeptic"], {})
    assert het.mode["competition"]["kind"] == "heterogeneous"
    cfg = load_config(env={})
    hom = new_compete_state("r", spec, DEMO, cfg, ["builder", "skeptic", "optimizer"], {},
                            same_model="deepseek:deepseek-flash")
    c = hom.mode["competition"]
    assert c["kind"] == "homogeneous" and set(c["models"].values()) == {"deepseek:deepseek-flash"}
    assert {cfg.role(a).max_tokens for a in hom.agents} == {c["settings"]["max_tokens"]}
    assert len(set(hom.budget.agent_caps_usd.values())) == 1
    fresh = load_config(env={})  # a resumed run gets the same models back
    apply_model_overrides(fresh, hom.mode)
    assert {fresh.role(a).model for a in hom.agents} == {"deepseek-flash"}
    with pytest.raises(FatalRunError):
        new_compete_state("r", spec, DEMO, cfg, ["builder"], {})
    with pytest.raises(FatalRunError):
        new_compete_state("r", spec, DEMO, cfg, ["builder", "skeptic"], {}, same_model="nomodel")


def test_winner_tie_break_is_seeded_and_last() -> None:
    ev = Evaluation(candidate_id="x", suite_version=1, spec_version=1,
                    ranking=RankingKey(passes_all_trusted=True, passes_all_accepted=True, accepted_passed=3,
                                       failure_clusters=0))
    assert winner_key(ev, 0, "run1", "a") > winner_key(ev, 1, "run1", "b")  # regressions beat the tie-break
    assert winner_key(ev, 0, "run1", "a") == winner_key(ev, 0, "run1", "a")


# --------------------------------------------------------------------------- CLI


def test_cli_compete_and_history(tmp_path) -> None:
    r = cli("compete", str(DEMO), "--mock", "--unsafe-local", "--agents", "builder,skeptic,optimizer",
            runs_dir=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "homogeneous" in r.stdout and "Winner: builder-r1" in r.stdout and "ava history" in r.stdout
    run_id = next(p.name for p in tmp_path.iterdir() if p.is_dir())
    h = cli("history", run_id, "--code", runs_dir=tmp_path)
    assert h.returncode == 0 and (tmp_path / run_id / "history.md").is_file()
    saved = (tmp_path / run_id / "history.md").read_text()
    assert "```diff" in saved and "Winner: builder-r1" in saved
    assert "## Competition history" in (tmp_path / run_id / "report.md").read_text()
    bad = cli("compete", str(DEMO), "--mock", "--unsafe-local", "--same-model", "deepseek:deepseek-flash",
              runs_dir=tmp_path)
    assert bad.returncode == 2 and "never calls a real model" in bad.stdout
    bad = cli("compete", str(DEMO), "--mock", "--unsafe-local", "--regression-policy", "maybe", runs_dir=tmp_path)
    assert bad.returncode == 2


@pytest.mark.parametrize("crash_after", ["ATTACK", "REPAIR_CANDIDATES", "EVALUATE"])
def test_a_crash_mid_round_resumes_to_the_same_result(tmp_path, crash_after) -> None:
    args = ("compete", str(DEMO), "--mock", "--unsafe-local", "--agents", "builder,skeptic,optimizer")
    r = cli(*args, runs_dir=tmp_path, env={"AVA_TEST_CRASH_AFTER": crash_after})
    assert r.returncode == 137, r.stdout + r.stderr
    run_id = next(p.name for p in tmp_path.iterdir() if p.is_dir())
    r = cli("resume", run_id, runs_dir=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    from ava.store import RunStore
    comp = RunStore(tmp_path / run_id).load_state().mode["competition"]
    assert comp["winner"]["version"] == "builder-r1" and comp["stop"]["reason"] == "max_rounds"
    assert [rec["scores"] for rec in comp["rounds"]][-1] == {
        "builder": {"version": "builder-r1", "trusted_ok": True, "mandatory_passed": 20, "mandatory_total": 20,
                    "accepted_passed": 15, "accepted_total": 15, "clusters": 0},
        "skeptic": {"version": "skeptic-r2", "trusted_ok": True, "mandatory_passed": 20, "mandatory_total": 20,
                    "accepted_passed": 15, "accepted_total": 15, "clusters": 0},
        "optimizer": {"version": "optimizer-r2", "trusted_ok": True, "mandatory_passed": 19, "mandatory_total": 20,
                      "accepted_passed": 14, "accepted_total": 15, "clusters": 1}}
