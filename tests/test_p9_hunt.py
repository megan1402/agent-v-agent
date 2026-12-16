"""Phase 9: bug-hunt mode (existing code under review), structured findings, repro tests, repair."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ava import findings as F
from ava.models import RunStateName, TestStatus
from ava.store import RunStore
from ava.target import RequirementSource, TargetError, doctest_tests, load_target, notes_source

from helpers import EXAMPLES, cli, resume, run, start_hunt

HUNT = EXAMPLES / "bughunt"
TARGET = HUNT / "durations.py"


def by_call(found: list[F.Finding]) -> dict[str, F.Finding]:
    return {f.call: f for f in found}


@pytest.fixture(scope="module")
def plain(tmp_path_factory):
    """Non-interactive hunt without repair."""
    orch, provider = start_hunt(TARGET, tmp_path_factory.mktemp("hunt"))
    assert run(orch) == RunStateName.DONE_WITH_FAILURES
    return orch, provider


@pytest.fixture(scope="module")
def repaired(tmp_path_factory):
    orch, provider = start_hunt(TARGET, tmp_path_factory.mktemp("hunt-repair"), repair=True)
    assert run(orch) == RunStateName.DONE_WITH_FAILURES
    return orch, provider


# --------------------------------------------------------------------------- target loading


def test_target_spec_comes_from_the_docstring_only() -> None:
    t = load_target(TARGET)
    assert t.function == "parse_duration" and t.spec.signature == "def parse_duration(s: str) -> int"
    assert "one or more components" in t.spec.description
    assert "_PATTERN" not in t.spec.description  # the code is never its own specification
    trusted = {(json.dumps(x.input.args), x.oracle.kind, getattr(x.oracle, "value", None),
                getattr(x.oracle, "exception", None)) for x in t.spec.trusted_tests}
    assert trusted == {('["1h30m"]', "exact", 5400, None), ('["45s"]', "exact", 45, None),
                       ('["2h"]', "exact", 7200, None), ('["1h1h"]', "raises", None, "ValueError")}
    assert all(x.trust.value == "trusted" for x in t.spec.trusted_tests)
    assert len(t.skipped_examples) == 1 and "not a single call" in t.skipped_examples[0]


def test_doctest_values_are_tagged_and_odd_examples_skipped() -> None:
    doc = """
    >>> f((1, 2), {3}, key=b"x")
    [1, 2]
    >>> f(1)
    >>> f(x)
    1
    >>> f(2)
    <object at 0x1>
    """
    tests, skipped = doctest_tests(doc, "f")
    (t,) = tests
    assert t.input.args == [{"__tuple__": [1, 2]}, {"__set__": [3]}]
    assert t.input.kwargs == {"key": {"__bytes_b64__": "eA=="}}
    assert len(skipped) == 3


def _write(tmp: Path, name: str, src: str) -> Path:
    p = tmp / name
    p.write_text(src)
    return p


def test_target_refusals(tmp_path: Path) -> None:
    with pytest.raises(TargetError, match="numpy"):
        load_target(_write(tmp_path, "a.py", "import numpy\n\ndef f(x):\n    return x\n"))
    with pytest.raises(TargetError, match="standard library"):
        load_target(_write(tmp_path, "b.py", "from .sibling import g\n\ndef f(x):\n    return g(x)\n"))
    with pytest.raises(TargetError, match="choose one with --function"):
        load_target(_write(tmp_path, "c.py", "def f(x):\n    return x\n\ndef g(x):\n    return x\n"))
    with pytest.raises(TargetError, match="no top-level function 'h'"):
        load_target(_write(tmp_path, "d.py", "def f(x):\n    return x\n"), "h")
    with pytest.raises(TargetError, match="async"):
        load_target(_write(tmp_path, "e.py", "async def f(x):\n    return x\n"))
    with pytest.raises(TargetError, match="only Python files"):
        load_target(_write(tmp_path, "f.txt", "def f(x):\n    return x\n"))
    bare = _write(tmp_path, "g.py", "import json, os.path\n\ndef _helper():\n    pass\n\ndef f(x=1, *a, k):\n"
                                    "    return x\n")
    ok = load_target(bare)
    assert ok.spec.signature == "def f(x=1, *a, k)" and "no docstring" in ok.spec.description
    with pytest.raises(TargetError, match="unknown requirement source kind"):
        load_target(bare, extra_sources=[RequirementSource(kind="issue", label="issue #1", text="x")])


def test_requirements_come_from_several_labelled_sources(tmp_path: Path) -> None:
    notes = _write(tmp_path, "notes.md", "Whitespace anywhere is invalid.\n\n>>> parse_duration(\"1m\")\n60\n"
                                         ">>> parse_duration(\"45s\")\n45\n")
    t = load_target(TARGET, extra_sources=[notes_source(notes)])
    assert "From the docstring of parse_duration():" in t.spec.description
    assert "From the developer notes (notes.md):\nWhitespace anywhere is invalid." in t.spec.description
    by_input = {json.dumps(x.input.args): x for x in t.spec.trusted_tests}
    assert len(t.spec.trusted_tests) == 5  # 4 docstring examples + "1m"; the repeated "45s" example is merged
    assert by_input['["1m"]'].rationale == "example in the developer notes (notes.md)"
    assert [s.kind for s in t.sources] == ["docstring", "notes"]
    assert t.sources[1].provenance()["chars"] == len(notes.read_text())


# --------------------------------------------------------------------------- classification


def test_findings_are_classified_by_evidence(plain) -> None:
    st = plain[0].state
    found = by_call(F.classify(st))
    confirmed = {c for c, f in found.items() if f.category == "confirmed_bug"}
    assert confirmed == {"parse_duration('')", "parse_duration('1h\\n')", "parse_duration('45s\\n')"}
    for c in confirmed:
        ev = " ".join(found[c].evidence)
        assert "high confidence" in ev and "cross-check" in ev and "verbatim" in ev and "reproduced" in ev
        assert found[c].severity == "high" and found[c].actual.startswith("returned")
    # explicit: one clause states it; derived: follows from several clauses, each quoted word for word
    assert "quoted verbatim from the specification: 'A duration" in " ".join(found["parse_duration('')"].evidence)
    derived = " ".join(found["parse_duration('45s\\n')"].evidence)
    assert "derived from clauses quoted verbatim" in derived and "neither a digit nor a unit letter" in derived
    # inferred: the adjudicator grounds it in a convention, not in the docstring -> stays potential
    pot = found["parse_duration('\\n')"]
    assert pot.category == "potential_bug" and pot.confidence == "medium"
    assert any(e.startswith("not confirmed because") and "inferred" in e for e in pot.evidence)
    # the spec does not say whether non-ASCII digits count: never a bug without the developer's answer
    amb = found["parse_duration('٣s')"]
    assert amb.category == "spec_ambiguity" and amb.actual == "returned 3"
    assert st.test(amb.test_id).status == TestStatus.UNRESOLVED
    # claims that did not hold up are reported as invalid, with the reason
    assert found["parse_duration('0h0m0s')"].category == "invalid"
    assert found["parse_duration('1h')"].category == "invalid"
    assert "3600 seconds" in found["parse_duration('1h')"].evidence[0]
    # passing tests are not findings; probes are observations, not findings
    assert "parse_duration('30m1h')" not in found and "parse_duration('99999999999999999999h')" not in found
    obs = F.observations(st)
    assert [o["observed"] for o in obs] == ["returned 359999999999999999996400"]
    # ids are ordered by category
    assert [f.id for f in F.classify(st)] == [f"F{i}" for i in range(1, len(found) + 1)]


def test_no_implementation_is_written_and_the_adjudicator_never_sees_code(plain) -> None:
    orch, provider = plain
    stages = [r.meta["stage"] for r in provider.requests]
    assert "solve" not in stages and "synthesize" not in stages and "verify_repair" not in stages
    assert [c.id for c in orch.state.candidates] == ["target"]
    assert orch.state.candidates[0].code == TARGET.read_text()
    for r in provider.requests:
        has_code = "_PATTERN" in r.user
        assert has_code == (r.meta["stage"] == "attack"), r.meta["stage"]
        if r.meta["stage"] in ("blackbox", "attack"):
            assert "EXISTING Python function" in r.system and "never treat what the code does" in r.system
    assert "validate" not in stages  # mock models are not validated; real ones are (one tiny call each)


def test_every_failing_claim_is_cross_checked_and_rerun(plain) -> None:
    st = plain[0].state
    crossed = {json.dumps(t.input.args) for t in st.tests if t.crosschecked}
    assert crossed == {'[""]', '["1h\\n"]', '["45s\\n"]', '["\\n"]'}
    assert set(st.mode["recheck"].values()) == {"reproduced"} and len(st.mode["recheck"]) == 4


def test_flaky_failures_are_unverified_not_bugs(plain) -> None:
    st = plain[0].state.model_copy(deep=True)
    tid = next(f.test_id for f in F.classify(st) if f.call == "parse_duration('')")
    st.mode["recheck"][tid] = "flaky: first wrong_output 0, then passed"
    f = by_call(F.classify(st))["parse_duration('')"]
    assert f.category == "unverified" and f.repro is None


def test_a_derivation_needs_every_premise_verbatim(plain) -> None:
    st = plain[0].state.model_copy(deep=True)
    t = next(t for t in st.tests if t.input.args == ["45s\n"])
    llm = next(a for a in t.adjudication_history if a.layer == "llm")
    llm.premises = [llm.premises[0], "a newline is never allowed"]  # one paraphrased premise
    f = by_call(F.classify(st))["parse_duration('45s\\n')"]
    assert f.category == "potential_bug"
    assert any("'a newline is never allowed' does not appear verbatim" in e for e in f.evidence)
    llm.premises, llm.derivation = llm.premises[:1], ""
    assert "derivation is missing" in " ".join(by_call(F.classify(st))["parse_duration('45s\\n')"].evidence)
    llm.requirement_basis = ""  # a verdict without grounding falls back to the verbatim-quote check
    assert by_call(F.classify(st))["parse_duration('45s\\n')"].category == "confirmed_bug"


def test_quote_check_is_verbatim_and_not_trivially_short(plain) -> None:
    st = plain[0].state
    assert F.quote_in_spec('"A duration is one or   more components."', st)
    assert not F.quote_in_spec("one or more", st)
    assert not F.quote_in_spec("trailing newlines are not allowed", st)


# --------------------------------------------------------------------------- outputs


def test_findings_json_and_repro_tests(plain, tmp_path: Path) -> None:
    st = plain[0].state
    found = F.classify(st)
    repro = F.repro_source(st, found)
    data = json.loads(F.to_json(st, found))
    assert data["format"] == "ava-findings/1" and data["state"] == "DONE_WITH_FAILURES"
    assert data["counts"]["confirmed_bug"] == 3 and data["counts"]["potential_bug"] == 1
    assert data["target"]["sha256"] == st.mode["target_sha256"] and "target_source" not in json.dumps(data)
    assert [s["kind"] for s in data["requirement_sources"]] == ["docstring"]
    assert data["repair"] is None and data["limitations"]
    # the counterexamples fail against the buggy file ...
    script = tmp_path / "repro_test.py"
    script.write_text(repro)
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 1
    assert sorted(line.split(":")[0] for line in out.stdout.splitlines()) == ["FAIL test_F1", "FAIL test_F2",
                                                                              "FAIL test_F3", "FAIL test_F4"]
    # ... and pass against a fixed version
    script.write_text(repro.replace(repr(str(TARGET)), repr(str(HUNT / "mock" / "repaired.py"))))
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout
    assert out.stdout.count("PASS") == 4


def test_report_has_a_findings_section(plain) -> None:
    from ava.report import markdown, verdict_line

    text = markdown(plain[0].state)
    assert "## Findings (bug hunt)" in text and "### Confirmed bugs" in text and "### Invalid findings" in text
    offense = text.split("## Offense / Defense (informational only)")[1].split("\n## ")[0]
    assert "- " not in offense  # no agent-vs-agent scores in a hunt: nobody wrote a candidate
    line = verdict_line(plain[0].state)
    assert "the code passes 10/14 mandatory tests; 3 confirmed bug(s), 1 potential bug(s)" in line


# --------------------------------------------------------------------------- repair


def test_repair_is_validated_and_the_original_is_untouched(repaired) -> None:
    orch, provider = repaired
    st = orch.state
    assert st.best_candidate_id == "repair-1" and not st.rejected_regressions
    found = by_call(F.classify(st))
    for call in ("parse_duration('')", "parse_duration('1h\\n')", "parse_duration('45s\\n')",
                 "parse_duration('\\n')"):
        assert found[call].repaired is True
    assert found["parse_duration('٣s')"].repaired is None  # ambiguities are not repair targets
    src, diff = F.repair_diff(st)
    assert "fullmatch" in src and "+++ b/durations.py (repaired by ava, not applied)" in diff
    assert st.candidate("target").code == TARGET.read_text()
    assert [r.meta["stage"] for r in provider.requests].count("verify_repair") == 1
    rep = F.report(st, F.classify(st))["repair"]
    assert rep["accepted_candidate"] == "repair-1" and rep["fixed_findings"] == ["F1", "F2", "F3", "F4"]
    assert any("fixes 4 of 4 failing test(s)" in e.message for e in st.events)


def test_a_regressing_repair_is_rejected_and_the_target_stays_best(tmp_path: Path) -> None:
    fixtures = tmp_path / "fx"
    shutil.copytree(HUNT / "mock", fixtures)
    bad = (HUNT / "mock" / "repaired.py").read_text().replace("hours * 3600", "hours * 3601")
    (fixtures / "repaired.py").write_text(bad)
    orch, provider = start_hunt(TARGET, tmp_path / "runs", repair=True, fixtures=fixtures)
    assert run(orch) == RunStateName.DONE_WITH_FAILURES
    st = orch.state
    assert st.best_candidate_id == "target"
    assert len(st.rejected_regressions) == 3  # max_repair_iterations, each rejected for regressing
    assert all("regression" in r.reason for r in st.rejected_regressions)
    assert F.repair_diff(st) is None
    assert all(f.repaired is None for f in F.classify(st))


def test_a_repair_that_fixes_nothing_is_rejected_even_without_regressions(tmp_path: Path) -> None:
    fixtures = tmp_path / "fx"
    shutil.copytree(HUNT / "mock", fixtures)
    (fixtures / "repaired.py").write_text(TARGET.read_text() + "\n# tidied up\n")  # behaves exactly the same
    orch, _ = start_hunt(TARGET, tmp_path / "runs", repair=True, fixtures=fixtures)
    assert run(orch) == RunStateName.DONE_WITH_FAILURES
    st = orch.state
    assert st.best_candidate_id == "target" and len(st.rejected_regressions) == 3
    assert all(r.reason == "fixes none of the 4 failing test(s) of target" and not r.regressed_tests
               for r in st.rejected_regressions)


def test_clarification_turns_an_ambiguity_into_a_developer_confirmed_bug(tmp_path: Path) -> None:
    orch, _ = start_hunt(TARGET, tmp_path, interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    (q,) = [q for q in orch.state.clarifications if q.id in orch.state.mode["open_questions"]]
    assert "decimal digits" in q.question
    q.answer = q.options[0]
    RunStore(orch.store.root).save_state(orch.state)
    orch2, _ = resume(orch.store.root)
    assert run(orch2) == RunStateName.DONE_WITH_FAILURES
    f = by_call(F.classify(orch2.state))["parse_duration('٣s')"]
    assert f.category == "confirmed_bug" and f.evidence[0].startswith("developer answered q1")


# --------------------------------------------------------------------------- failures and the CLI


def test_a_module_that_cannot_import_fails_before_any_llm_call(tmp_path: Path) -> None:
    bad = _write(tmp_path, "broken.py", 'raise RuntimeError("boom at import")\n\ndef f(x):\n    """Return x."""\n'
                                        "    return x\n")
    orch, provider = start_hunt(bad, tmp_path / "runs", fixtures=HUNT / "mock")
    assert run(orch) == RunStateName.FAILED
    assert "could not be imported in the sandbox" in orch.state.final_message
    assert "boom at import" in orch.state.final_message
    assert provider.requests == []


def test_cli_hunt_writes_findings_and_exits_1_on_bugs(tmp_path: Path) -> None:
    out = cli("hunt", str(TARGET), "--mock", "--unsafe-local", "--non-interactive", "--repair", runs_dir=tmp_path)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "confirmed bugs: 3" in out.stdout and "[fixed by repair]" in out.stdout
    (root,) = [p for p in tmp_path.iterdir() if p.is_dir()]
    for name in ("findings.json", "repro_test.py", "repaired.py", "repair.diff", "report.md", "state.json"):
        assert (root / name).is_file(), name
    shown = cli("show", root.name, "--no-code", runs_dir=tmp_path)
    assert shown.returncode == 0 and "Findings about your code" in shown.stdout
    state_before = (root / "state.json").read_text()
    # sandboxed reproduction: against the file as it is now, a fixed copy, and the accepted repair
    rep = cli("repro", root.name, "--unsafe-local", runs_dir=tmp_path)
    assert rep.returncode == 1 and "0/4 fixed" in rep.stdout and "unchanged since the hunt" in rep.stdout
    fixed = tmp_path / "durations.py"
    fixed.write_text((HUNT / "mock" / "repaired.py").read_text())
    rep = cli("repro", root.name, "--unsafe-local", "--file", str(fixed), runs_dir=tmp_path)
    assert rep.returncode == 0 and "4/4 fixed" in rep.stdout and "changed since the hunt" in rep.stdout
    rep = cli("repro", root.name, "--unsafe-local", "--repaired", runs_dir=tmp_path)
    assert rep.returncode == 0 and "4/4 fixed" in rep.stdout
    assert (root / "state.json").read_text() == state_before  # reproduction never changes the run


def test_cli_hunt_refuses_unsupported_targets(tmp_path: Path) -> None:
    src = _write(tmp_path, "uses_numpy.py", "import numpy\n\ndef f(x):\n    return x\n")
    out = cli("hunt", str(src), "--mock", "--unsafe-local", runs_dir=tmp_path / "runs")
    assert out.returncode == 2 and "standard library" in out.stdout
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())
    plain = _write(tmp_path, "plain.py", 'def f(x: int) -> int:\n    """Double x."""\n    return 2 * x\n')
    out = cli("hunt", str(plain), "--mock", "--unsafe-local", runs_dir=tmp_path / "runs")
    assert out.returncode == 2 and "replays recorded answers" in out.stdout


def test_existing_task_runs_are_unaffected_by_hunt_mode(tmp_path: Path) -> None:
    from helpers import start

    orch, provider = start(EXAMPLES / "parse_duration", tmp_path)
    assert run(orch) == RunStateName.DONE
    assert "workflow" not in orch.state.mode
    assert any(r.meta["stage"] == "solve" for r in provider.requests)
    adjudications = [r for r in provider.requests if r.meta["stage"] == "adjudicate"]
    assert adjudications and not any("requirement_basis" in r.user + r.system for r in adjudications)


def test_only_hunts_ask_the_adjudicator_for_grounding(plain) -> None:
    adjudications = [r for r in plain[1].requests if r.meta["stage"] == "adjudicate"]
    assert adjudications and all("requirement_basis" in r.system and "derived" in r.user for r in adjudications)


def test_roles_come_from_configuration_not_from_the_engine() -> None:
    from ava.config import run_roles

    assert run_roles(["a", "b", "c"]) == ["a", "b", "c", "adjudicator", "synthesizer"]
    assert run_roles(["solo"], synthesizer=False) == ["solo", "adjudicator"]


def _docker() -> tuple[bool, str]:
    import asyncio

    from ava.execution import docker_available

    return asyncio.run(docker_available())


DOCKER_OK, DOCKER_REASON = _docker()


@pytest.mark.skipif(not DOCKER_OK, reason=f"Docker daemon unavailable: {DOCKER_REASON[:120]}")
def test_cli_hunt_in_the_docker_sandbox(tmp_path: Path) -> None:
    out = cli("hunt", str(TARGET), "--mock", "--non-interactive", runs_dir=tmp_path, timeout=400)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "target imports cleanly in the sandbox (docker)" in out.stdout
    (root,) = [p for p in tmp_path.iterdir() if p.is_dir()]
    data = json.loads((root / "findings.json").read_text())
    assert data["counts"]["confirmed_bug"] == 3 and data["counts"]["spec_ambiguity"] == 1
    assert data["repair"] is None and not (root / "repaired.py").exists()
    rep = cli("repro", root.name, runs_dir=tmp_path, timeout=300)
    assert rep.returncode == 1 and "0/4 fixed (run in docker)" in rep.stdout


def test_hunt_survives_a_hard_crash_and_resumes(tmp_path: Path) -> None:
    out = cli("hunt", str(TARGET), "--mock", "--unsafe-local", "--non-interactive", runs_dir=tmp_path,
              env={"AVA_TEST_CRASH_AFTER": "ADJUDICATE"})
    assert out.returncode == 137
    (root,) = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert not (root / "findings.json").exists()
    out = cli("resume", root.name, runs_dir=tmp_path)
    assert out.returncode == 1, out.stdout + out.stderr
    data = json.loads((root / "findings.json").read_text())
    assert data["counts"]["confirmed_bug"] == 3 and data["counts"]["potential_bug"] == 1
