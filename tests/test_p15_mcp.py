"""Phase 1: AVA as an MCP server, driven over stdio by the official MCP client, exactly as Copilot connects.

Mock models only. Competitions here use the unsafe local runner, which only the server's own environment
(AVA_MCP_UNSAFE_LOCAL=1, set by this test like a person would in their MCP configuration) can allow."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

mcp = pytest.importorskip("mcp")
from mcp import Client  # noqa: E402
from mcp.client.stdio import StdioServerParameters  # noqa: E402

from helpers import ROOT  # noqa: E402

TOOLS = {"ava_models", "ava_estimate", "ava_ask", "ava_compete", "ava_status", "ava_result", "ava_cancel",
         "ava_jobs"}


def params(runs: Path, **env: str) -> StdioServerParameters:
    e = {**os.environ, "AVA_RUNS_DIR": str(runs), "AVA_MCP_UNSAFE_LOCAL": "1", **env}
    return StdioServerParameters(command=sys.executable, args=["-m", "ava.mcp_server"], env=e, cwd=str(ROOT))


def data(result: Any) -> Any:
    text = result.content[0].text if result.content else ""
    try:
        return json.loads(text)
    except ValueError:
        return text


async def call(client: Client, name: str, **args: Any) -> Any:
    return data(await client.call_tool(name, args))


async def until_done(client: Client, job: str) -> dict:
    for _ in range(20):
        st = await call(client, "ava_status", job_id=job, wait_seconds=30)
        if not st["running"]:
            return st
    raise AssertionError(f"job {job} did not finish: {st}")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    """One server for the scenario: list tools, ask, compete, list jobs."""
    runs = tmp_path_factory.mktemp("mcp")

    async def scenario() -> dict:
        out: dict = {}
        async with Client(params(runs)) as client:
            out["tools"] = {t.name for t in (await client.list_tools()).tools}
            out["models"] = await call(client, "ava_models")
            out["estimate"] = await call(client, "ava_estimate", request="Is this thread-safe?",
                                         context="x = 1", models=["deepseek", "gemini"], rounds=1)
            ask = await call(client, "ava_ask", request="Is get_user thread-safe?", context="def get_user(): ...",
                             models=["builder", "skeptic"], mock=True)
            out["ask"] = ask
            out["ask_status"] = await until_done(client, ask["job_id"])
            out["ask_result"] = await call(client, "ava_result", job_id=ask["job_id"])
            comp = await call(client, "ava_compete", task_dir="examples/compete_demo", rounds=3, mock=True,
                              models=["builder", "skeptic", "optimizer"])
            out["compete"] = comp
            out["compete_status"] = await until_done(client, comp["job_id"])
            out["compete_result"] = await call(client, "ava_result", job_id=comp["job_id"])
            out["jobs"] = await call(client, "ava_jobs")
        return out

    return run(scenario()), runs


def test_the_server_offers_both_workflows_and_the_job_tools(session) -> None:
    assert session[0]["tools"] == TOOLS


def test_models_and_estimate_make_no_calls(session) -> None:
    out = session[0]
    assert {"deepseek", "gemini", "gpt_oss"} <= set(out["models"]["models"]) and out["models"]["judge"]
    assert "ava.toml" in out["models"]["to_add_a_model"]
    assert out["estimate"]["at_most_usd"] > 0 and out["estimate"]["models"] == ["deepseek", "gemini"]


def test_ask_runs_as_a_job_and_returns_the_synthesized_answer(session) -> None:
    out, runs = session
    assert out["ask"]["mock"] and out["ask"]["kind"] == "ask"
    st = out["ask_status"]
    assert st["status"] == "done" and st["finished"] and st["progress"][-1] == "finished: done"
    assert out["ask_result"].startswith(f"Job {out['ask']['job_id']} (ask): done")
    assert "# Final answer" in out["ask_result"] and "Upheld critiques" in out["ask_result"]
    # the request and context the client sent are what the run used
    saved = json.loads((runs / out["ask"]["job_id"] / "ask.json").read_text())
    assert saved["request"] == "Is get_user thread-safe?" and saved["context"].endswith("def get_user(): ...")


def test_compete_runs_the_sandboxed_engine_and_returns_the_winner_code(session) -> None:
    out, _ = session
    st = out["compete_status"]
    assert st["finished"] and st["status"] in ("DONE", "DONE_WITH_FAILURES")
    res = out["compete_result"]
    assert "## Winning implementation: builder-r1" in res and "```python" in res and "def merge_intervals" in res
    assert "### Round 1" in res and "evidence, not proof" in res


def test_jobs_lists_both(session) -> None:
    kinds = {j["kind"] for j in session[0]["jobs"]["jobs"]}
    assert kinds == {"ask", "compete"}


def test_paid_jobs_need_a_budget_within_the_servers_limit(tmp_path) -> None:
    async def go() -> list:
        async with Client(params(tmp_path, AVA_MCP_MAX_BUDGET_USD="0.50")) as client:
            return [await call(client, "ava_ask", request="q"),
                    await call(client, "ava_ask", request="q", budget_usd=0.75),
                    await call(client, "ava_compete", request="r", signature="def f(x: int) -> int"),
                    await call(client, "ava_compete", task_dir="../etc", budget_usd=0.1),
                    await call(client, "ava_compete", request="r", signature="def f(x: int) -> int", mock=True),
                    await call(client, "ava_ask", request="q", budget_usd=0.1, models=["nobody"]),
                    await call(client, "ava_ask", request="q", mock=True, models=["deepseek"])]

    replies = run(go())
    assert "needs budget_usd" in replies[0]["error"]
    assert "above this server's limit of $0.50" in replies[1]["error"]
    assert "needs budget_usd" in replies[2]["error"]
    assert "under examples/" in replies[3]["error"]
    assert "mock competitions replay recorded answers" in replies[4]["error"]
    assert "unknown model name" in replies[5]["error"]
    assert "demo players" in replies[6]["error"]  # a scripted answer never carries a real model's name
    assert not list(tmp_path.glob("*/job.json"))  # nothing was started


def test_mock_only_mode_refuses_every_real_job_but_runs_mock_jobs(tmp_path) -> None:
    """AVA_MCP_MOCK_ONLY=1 is enforced by the server: a client cannot start a paid job, even with a valid budget."""
    async def go() -> tuple:
        async with Client(params(tmp_path, AVA_MCP_MOCK_ONLY="1", AVA_MCP_MAX_BUDGET_USD="1.00")) as client:
            refused = [await call(client, "ava_ask", request="q", budget_usd=0.10),
                       await call(client, "ava_compete", request="r", signature="def f(x: int) -> int",
                                  budget_usd=0.10),
                       await call(client, "ava_compete", task_dir="examples/compete_demo", budget_usd=0.10)]
            started = not list(tmp_path.glob("*/job.json"))
            models = await call(client, "ava_models")
            ask = await call(client, "ava_ask", request="q", mock=True)
            st = await until_done(client, ask["job_id"])
            return refused, started, models, st

    refused, nothing_started, models, st = run(go())
    for reply in refused:
        assert "mock-only mode" in reply["error"]
    assert nothing_started
    assert models["mock_only"] is True and models["max_budget_usd_per_job"] == 0.0
    assert st["status"] == "done"


def test_cancel_stops_a_running_job_and_keeps_its_state(tmp_path) -> None:
    async def go() -> tuple:
        async with Client(params(tmp_path, AVA_MOCK_LATENCY="3")) as client:
            job = await call(client, "ava_ask", request="q", models=["builder", "skeptic"], mock=True)
            running = await call(client, "ava_status", job_id=job["job_id"])
            cancelled = await call(client, "ava_cancel", job_id=job["job_id"])
            result = await call(client, "ava_result", job_id=job["job_id"])
            return running, cancelled, result

    running, cancelled, result = run(go())
    assert running["running"]
    assert not cancelled["running"] and cancelled["status"] == "cancelled"
    assert cancelled["cancel"] == "stopped with Ctrl-C (state saved)"
    assert ": cancelled" in result.splitlines()[0]


def test_unknown_job_ids_are_refused(tmp_path) -> None:
    async def go() -> list:
        async with Client(params(tmp_path)) as client:
            return [await call(client, "ava_status", job_id="../../etc"),
                    await call(client, "ava_result", job_id="nope")]

    bad_path, missing = run(go())
    assert "not a job id" in bad_path["error"] and missing.startswith("error: no job")


def test_the_unsafe_runner_is_never_a_tool_argument() -> None:
    from ava.mcp_server import ava_compete
    import inspect
    assert not any("unsafe" in p for p in inspect.signature(ava_compete).parameters)


# --------------------------------------------------------------------------- competitions from a plain request


def test_cli_compete_from_a_request_and_signature(tmp_path) -> None:
    from helpers import EXAMPLES, cli

    demo = EXAMPLES / "compete_demo"
    request = ("Merge every group of overlapping closed integer intervals [start, end] and return them sorted by "
               "start. Intervals that touch are merged. Do not modify the input.\n\n"
               ">>> merge_intervals([[1, 3], [2, 6]])\n[[1, 6]]\n")
    r = cli("compete", "--request", request, "--signature",
            "def merge_intervals(intervals: list[list[int]]) -> list[list[int]]", "--mock", "--mock-dir",
            str(demo / "mock"), "--unsafe-local", "--agents", "builder,skeptic,optimizer", "--rounds", "3",
            runs_dir=tmp_path)
    assert r.returncode in (0, 1), r.stdout + r.stderr
    (state_file,) = tmp_path.glob("*/state.json")
    state = json.loads(state_file.read_text())
    spec = state["spec_versions"][0]
    assert spec["function_name"] == "merge_intervals" and request.strip() in spec["description"]
    assert len(spec["trusted_tests"]) == 1  # the >>> example
    assert state["mode"]["competition"]["winner"]["version"]


@pytest.mark.parametrize("args, message", [
    (["examples/compete_demo", "--request", "x"], "either a task folder or --request"),
    (["--request", "x"], "--request needs --signature"),
    (["--request", "x", "--signature", "not python"], "unusable --signature"),
    (["examples/compete_demo", "--signature", "def f() -> int"], "--signature only goes with --request"),
])
def test_cli_compete_request_arguments_are_checked(tmp_path, args, message) -> None:
    from helpers import cli

    r = cli("compete", *args, "--mock", runs_dir=tmp_path)
    assert r.returncode == 2 and message in r.stdout
