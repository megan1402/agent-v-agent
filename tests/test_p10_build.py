"""Phase 10: build from a plain request (ava build): interface draft, request as the spec, result writing."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ava.adjudication import deterministic, param_type_mismatch
from ava.build import BuildError, check_interface, new_build_state, spec_from_request
from ava.models import ExactOracle, Phase, RunStateName, TestCase, TestInput, TestStatus

from helpers import EXAMPLES, cli, mock_config, resume, run, start_build

REQUEST = (EXAMPLES / "plain_request" / "request.md").read_text()
FIXTURES = EXAMPLES / "parse_duration" / "mock"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    orch, provider = start_build(REQUEST, tmp_path_factory.mktemp("build"), FIXTURES)
    assert run(orch) == RunStateName.DONE
    return orch, provider


def stages(provider) -> list[str]:
    return [r.meta["stage"] for r in provider.requests]


def test_the_request_is_the_spec_and_the_draft_is_labelled(built) -> None:
    st, provider = built[0].state, built[1]
    spec = st.spec
    assert spec.function_name == "parse_duration" and spec.signature == "def parse_duration(s: str) -> int"
    assert spec.task_id == st.task_id == "build.parse_duration"
    assert spec.description.startswith("From the developer's request:\nWrite a function that parses")
    assert "Interface chosen by AVA (builder), not written by the developer" in spec.description
    assert "single str argument named s" in spec.description  # the draft's assumption is visible, labelled
    # the >>> examples in the request are trusted tests
    assert {json.dumps(t.input.args): t.oracle.value for t in spec.trusted_tests} == {'["1h30m"]': 5400,
                                                                                    '["45s"]': 45}
    assert spec.enforce_param_types and "Use only the Python standard library." in spec.constraints
    assert st.mode["interface_drafted"] and st.mode["build"] and st.mode["workflow"] == "adversarial"
    # one draft call, by the first agent, before anything else; then the full adversarial pipeline
    seq = stages(provider)
    assert seq[0] == "draft" and seq.count("draft") == 1 and provider.requests[0].meta["agent"] == "builder"
    assert {"solve", "blackbox", "attack", "adjudicate", "synthesize"} <= set(seq)
    assert json.loads((Path(built[0].store.root) / "spec_v1.json").read_text())["function_name"] == "parse_duration"


def test_inputs_outside_the_drafted_types_are_rejected_deterministically(built) -> None:
    st = built[0].state
    none_test = next(t for t in st.tests if t.input.args == [None])
    assert none_test.status == TestStatus.REJECTED and none_test.adjudication.layer == "deterministic"
    assert "s does not fit its declared type" in none_test.adjudication.reasoning


def test_param_type_rules() -> None:
    spec, _ = spec_from_request("x", "f", "def f(s: str, *xs: int, k: list[int] | None = None, **kw: float)")
    assert param_type_mismatch(spec, ["a", 1, 2], {"k": [1], "z": 1.5}) is None
    assert param_type_mismatch(spec, [None], {}) == "s"
    assert param_type_mismatch(spec, ["a", 1, "x"], {}) == "xs"
    assert param_type_mismatch(spec, ["a"], {"k": ["a"]}) == "k"
    assert param_type_mismatch(spec, ["a"], {"z": "q"}) == "kw"
    # off by default: benchmark/task specs keep sending such tests to the adjudicator
    t = TestCase(author="builder", phase=Phase.BLACKBOX, input=TestInput(args=[None]),
                 oracle=ExactOracle(value=0), rationale="")
    assert deterministic(t, spec) is not None
    spec.enforce_param_types = False
    assert deterministic(t, spec) is None


def test_interface_checks() -> None:
    assert check_interface("f", "def f(a: int) -> int:") == "def f(a: int) -> int"
    for name, sig, msg in [("f", "async def f()", "plain"), ("f", "def g()", "defines g"),
                           ("class", "def class()", "not a usable"), ("_f", "def _f()", "not a usable"),
                           ("f", "def f(:", "not valid Python"), ("f", "def f(): pass\ndef h()", "plain")]:
        with pytest.raises(BuildError, match=msg):
            check_interface(name, sig)
    cfg = mock_config()
    with pytest.raises(BuildError, match="empty"):
        new_build_state("r", "  ", cfg, ["builder", "skeptic"], {}, FIXTURES)
    with pytest.raises(BuildError, match="not a usable"):
        new_build_state("r", "x", cfg, ["builder", "skeptic"], {}, FIXTURES, function="not-a-name")


def test_a_given_signature_skips_the_draft(tmp_path: Path) -> None:
    orch, provider = start_build(REQUEST, tmp_path, FIXTURES, signature="def parse_duration(s: str) -> int")
    assert orch.state.mode["interface_drafted"] and "Interface chosen by AVA" not in orch.state.spec.description
    assert run(orch) == RunStateName.DONE
    assert "draft" not in stages(provider)


def test_an_invalid_draft_is_retried_then_fails_cleanly(tmp_path: Path) -> None:
    fixtures = tmp_path / "fx"
    shutil.copytree(FIXTURES, fixtures)
    bad = {"function_name": "parse_duration", "signature": "def wrong(s)", "title": "t", "input_requirements": "",
           "output_requirements": "", "assumptions": []}
    (fixtures / "draft__builder.json").write_text(json.dumps({"response": bad}))
    orch, provider = start_build(REQUEST, tmp_path / "runs", fixtures)
    assert run(orch) == RunStateName.FAILED
    assert stages(provider) == ["draft", "draft"]  # one validation retry, then nothing else is spent
    assert "could not draft a valid interface" in orch.state.final_message


def test_the_draft_must_use_a_requested_function_name(tmp_path: Path) -> None:
    orch, provider = start_build(REQUEST, tmp_path, FIXTURES, function="to_seconds")
    assert run(orch) == RunStateName.FAILED
    assert "drafted parse_duration() but you asked for to_seconds()" in orch.state.final_message
    assert stages(provider) == ["draft"]


def test_cli_build_writes_the_result_only_when_it_passes(tmp_path: Path) -> None:
    out = tmp_path / "proj" / "durations.py"
    proc = cli("build", "--from", "examples/plain_request/request.md", "--mock", "--mock-dir", str(FIXTURES),
               "--unsafe-local", "--non-interactive", "-o", str(out), runs_dir=tmp_path / "runs")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "interface drafted by builder: def parse_duration(s: str) -> int" in proc.stdout
    assert f"written to {out}" in proc.stdout
    (root,) = (tmp_path / "runs").iterdir()
    assert out.read_text() == (root / "solution.py").read_text() and "def parse_duration" in out.read_text()
    # an existing file is never replaced without --force
    again = cli("build", "parse durations", "--mock", "--mock-dir", str(FIXTURES), "--unsafe-local",
                "-o", str(out), runs_dir=tmp_path / "runs")
    assert again.returncode == 2 and "already exists; use --force" in again.stdout
    for args, msg in [(("build",), "either as text or with --from"),
                      (("build", "x", "--from", "examples/plain_request/request.md"), "either as text or with --from"),
                      (("build", "x", "--mock"), "needs --mock-dir"),
                      (("build", "x", "-o", "out.txt"), "must be a .py file")]:
        p = cli(*args, runs_dir=tmp_path / "runs")
        assert p.returncode == 2 and msg in p.stdout, (args, p.stdout)


def test_failing_code_is_not_written_into_the_project(built, tmp_path: Path) -> None:
    from ava import cli as C
    from ava.store import RunStore

    st = built[0].state.model_copy(deep=True)
    out = tmp_path / "result.py"
    st.mode["output_file"] = str(out)
    store = RunStore.create(tmp_path / "runs", "build")
    C._build_outputs(st, store, RunStateName.DONE_WITH_FAILURES)
    assert not out.exists() and (store.root / "solution.py").is_file()
    out.write_text("# appeared during the build\n")  # not there at the start, no --force: left alone
    C._build_outputs(st, store, RunStateName.DONE)
    assert out.read_text() == "# appeared during the build\n"
    st.mode["force"] = True
    C._build_outputs(st, store, RunStateName.DONE)
    assert "def parse_duration" in out.read_text()


def test_interactive_build_pauses_for_questions_and_writes_after_resume(tmp_path: Path) -> None:
    orch, _ = start_build(REQUEST, tmp_path, FIXTURES, interactive=True)
    assert run(orch) == RunStateName.AWAITING_CLARIFICATION
    for q in orch.state.clarifications:
        if q.id in orch.state.mode.get("open_questions", []):
            q.answer = q.options[0]
    orch.store.save_state(orch.state)
    orch2, provider2 = resume(Path(orch.store.root))
    assert run(orch2) in (RunStateName.DONE, RunStateName.DONE_WITH_FAILURES)
    assert "draft" not in stages(provider2)  # the interface is drafted once, never again on resume
    assert orch2.state.spec.function_name == "parse_duration"

