"""AVA as an MCP server (stdio), for GitHub Copilot Chat and other MCP clients.

Two workflows, each a background job (see ``ava.jobs``):

* ``ava_ask``: several models answer independently, critique each other anonymously, revise their own answers, and
  an independent judge synthesizes the final answer. Nothing is executed. For explanations, designs, reviews and
  code changes that the client (Copilot) applies itself.
* ``ava_compete``: the sandbox-verified competition for ONE Python function: independent implementations, attacks
  validated by execution, revisions, a winner chosen by test results only.

Then ``ava_status`` (progress, can wait), ``ava_result``, ``ava_cancel``, ``ava_jobs``; ``ava_models`` and
``ava_estimate`` make no model calls.

Safety: the server never offers the unsafe local runner (the person sets ``AVA_MCP_UNSAFE_LOCAL=1`` in the server's
own configuration to allow it, for development). A paid job needs an explicit budget, at most
``AVA_MCP_MAX_BUDGET_USD`` (default $1.00). Competitions from a task folder are limited to ``examples/`` (a task
folder can contain trusted code that runs on this machine).

Run: ``python -m ava.mcp_server`` (needs ``pip install -e .[mcp]``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from ava.config import REPO_ROOT, ConfigError, apply_mock, load_config
from ava.jobs import JobError, Jobs

MAX_WAIT_S = 50.0
ASK_DEMO = REPO_ROOT / "examples" / "ask_demo" / "mock"
EXAMPLES = REPO_ROOT / "examples"

INSTRUCTIONS = """AVA runs several AI models against each other to get more reliable answers and code.
- ava_ask: for questions, designs, reviews, explanations and code changes. Models answer independently, criticise
  each other anonymously, revise, and an independent judge writes the final answer. Nothing is executed: you
  (the assistant) apply any code changes from the final answer yourself, after the user agrees.
- ava_compete: for ONE self-contained Python function whose behaviour can be tested. Models write competing
  implementations, attack each other's code with tests that are validated and executed in a sandbox, and revise.
  The winner is chosen by test results only. Takes minutes; returns the winning code for you to apply.
Both start a background job and return a job_id at once. Then call ava_status(job_id, wait_seconds=45) until
finished, and ava_result(job_id). Real (paid) jobs need budget_usd: tell the user the amount before starting, and
use ava_estimate first for ava_ask. mock=true is free and replays recorded demo answers that are NOT about the
user's request (for trying the tools only)."""

server = MCPServer(name="ava", title="AVA: adversarial multi-model answers and code", instructions=INSTRUCTIONS)
_jobs: Optional[Jobs] = None


def jobs() -> Jobs:
    global _jobs
    if _jobs is None:
        _jobs = Jobs(load_config().runs_dir)
    return _jobs


def max_budget() -> float:
    return float(os.environ.get("AVA_MCP_MAX_BUDGET_USD", "1.0"))


def mock_only() -> bool:
    """AVA_MCP_MOCK_ONLY=1 in the server's configuration: refuse every real (paid) job, whatever the arguments."""
    return os.environ.get("AVA_MCP_MOCK_ONLY", "").strip() == "1"


def _budget(budget_usd: Optional[float], mock: bool) -> float:
    if mock:
        return float(budget_usd or 1.0)
    if mock_only():
        raise JobError("this AVA server is in mock-only mode (AVA_MCP_MOCK_ONLY=1 in its configuration): only "
                       "mock=true jobs can run. Real jobs are refused, whatever the budget.")
    if budget_usd is None or budget_usd <= 0:
        raise JobError("a real (paid) job needs budget_usd > 0: the most it may cost in total. Ask the user.")
    if budget_usd > max_budget():
        raise JobError(f"budget_usd {budget_usd} is above this server's limit of ${max_budget():.2f} "
                       "(AVA_MCP_MAX_BUDGET_USD in the server configuration)")
    return float(budget_usd)


def _models(models: Optional[list[str]], mock: bool = False) -> list[str]:
    if not models:
        return []
    cfg = load_config()
    if mock:
        apply_mock(cfg)
    unknown = [m for m in models if m not in cfg.agents]
    if unknown:
        raise JobError(f"unknown model name(s) {unknown}; available: {', '.join(cfg.agents)} "
                       + ("(demo players: a mock job replays scripted answers, not real models)" if mock
                          else "(see ava_models)"))
    return list(models)


def _error(e: Exception) -> dict[str, Any]:
    return {"error": str(e)}


READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@server.tool(annotations=READ_ONLY)
def ava_models() -> dict[str, Any]:
    """The models AVA can use (names for the `models` argument), the independent judge, and price per million
    tokens. No model calls."""
    cfg = load_config()
    out = {}
    for name, role in cfg.agents.items():
        price = cfg.price(role.model)
        out[name] = {"model": f"{role.provider}:{role.model}", "default": name in cfg.default_agents,
                     "usd_per_mtok_in_out": [price.input_per_mtok, price.output_per_mtok] if price else None}
    judge = cfg.adjudicator
    return {"models": out, "judge": f"{judge.provider}:{judge.model}",
            "to_add_a_model": f"edit {REPO_ROOT / 'ava.toml'}, section ADD MORE MODELS HERE",
            "max_budget_usd_per_job": 0.0 if mock_only() else max_budget(), "mock_only": mock_only()}


@server.tool(annotations=READ_ONLY)
def ava_estimate(request: str, context: str = "", models: Optional[list[str]] = None, rounds: int = 1
                 ) -> dict[str, Any]:
    """The most an ava_ask job can cost (every call using its whole output limit, no retries). No model calls."""
    from ava.ask import AskError, worst_case_usd

    try:
        cfg = load_config()
        names = _models(models) or list(cfg.default_agents)
        worst = worst_case_usd(cfg, names, rounds, request, context)
    except (AskError, JobError, ConfigError) as e:
        return _error(e)
    return {"at_most_usd": round(worst, 4), "models": names, "rounds": rounds,
            "note": "typical cost is well below this; pass at least this as budget_usd to allow every round"}


@server.tool()
async def ava_ask(request: str, budget_usd: Optional[float] = None, context: str = "",
                  models: Optional[list[str]] = None, rounds: int = 1, mock: bool = False) -> dict[str, Any]:
    """Start a multi-model answer: independent answers, anonymous cross-critique, self-revision (`rounds` times,
    0-3), synthesis by an independent judge. `context`: the code, files or notes the models need (only this is
    shared; the models cannot read the repository). `budget_usd`: required unless mock; the most it may cost in
    total. Returns a job_id: then ava_status(job_id, wait_seconds=45) and ava_result(job_id)."""
    try:
        budget = _budget(budget_usd, mock)
        names = _models(models, mock)
        j = jobs()
        token = j.token()
        args = ["--from", str(j.write_input(f"{token}.request.md", request)), "--rounds", str(rounds),
                "--budget", str(budget)]
        if context.strip():
            args += ["--context-file", str(j.write_input(f"{token}.context.txt", context))]
        if names:
            args += ["--agents", ",".join(names)]
        if mock:
            args += ["--mock", "--mock-dir", str(ASK_DEMO)]
        run_id = await j.start("ask", args, token)
    except (JobError, ConfigError) as e:
        return _error(e)
    return {"job_id": run_id, "kind": "ask", "budget_usd": budget, "mock": mock,
            "next": "call ava_status with this job_id and wait_seconds=45 until finished, then ava_result"}


@server.tool()
async def ava_compete(request: str = "", signature: str = "", budget_usd: Optional[float] = None,
                      models: Optional[list[str]] = None, rounds: int = 3, mock: bool = False,
                      task_dir: str = "") -> dict[str, Any]:
    """Start a sandbox-verified competition for ONE self-contained Python function. `request`: the full
    requirements in plain words (lines like `>>> f(1)` followed by the expected result become trusted examples).
    `signature`: the exact header, e.g. "def parse_duration(s: str) -> int". The models write implementations,
    attack each other's code with tests that are validated and run in a Docker sandbox, and revise (`rounds`
    attack rounds, 1-5). The winner is chosen by test results only. `budget_usd`: required unless mock.
    `task_dir`: instead of request+signature, a task folder under examples/ (mock runs need one with recorded
    answers, e.g. "examples/compete_demo"). Returns a job_id: then ava_status / ava_result."""
    try:
        budget = _budget(budget_usd, mock)
        names = _models(models, mock)
        if not 1 <= rounds <= 5:
            raise JobError("rounds must be between 1 and 5")
        j = jobs()
        token = j.token()
        if task_dir:
            folder = (REPO_ROOT / task_dir).resolve()
            if not folder.is_relative_to(EXAMPLES.resolve()) or not (folder / "task.toml").is_file():
                raise JobError("task_dir must be a task folder under examples/ (with a task.toml)")
            args = [str(folder)]
        else:
            if mock:
                raise JobError("mock competitions replay recorded answers for a known task: pass "
                               "task_dir='examples/compete_demo' (or use mock=false with request and signature)")
            if not request.strip() or not signature.strip():
                raise JobError("give request and signature (or task_dir)")
            args = ["--request-file", str(j.write_input(f"{token}.request.md", request)),
                    "--signature", signature]
        args += ["--rounds", str(rounds), "--budget", str(budget)]
        if names:
            args += ["--agents", ",".join(names)]
        if mock:
            args += ["--mock"]
        if os.environ.get("AVA_MCP_UNSAFE_LOCAL") == "1":
            args += ["--unsafe-local"]  # set by the person in the server configuration, never by a tool call
        run_id = await j.start("compete", args, token)
    except (JobError, ConfigError) as e:
        return _error(e)
    return {"job_id": run_id, "kind": "compete", "budget_usd": budget, "mock": mock,
            "next": "call ava_status with this job_id and wait_seconds=45 until finished, then ava_result"}


@server.tool(annotations=READ_ONLY)
async def ava_status(job_id: str, wait_seconds: float = 0) -> dict[str, Any]:
    """Progress of a job: status, phase, recent steps, cost so far. `wait_seconds` (up to 50): wait for the job to
    finish before answering, to avoid polling quickly."""
    try:
        return await jobs().wait(job_id, min(max(wait_seconds, 0), MAX_WAIT_S))
    except JobError as e:
        return _error(e)


@server.tool(annotations=READ_ONLY)
def ava_result(job_id: str) -> str:
    """The result of a job, as markdown. ava_ask: the final answer, then how it was reached (agreements,
    disagreements, critiques upheld or dismissed, caveats, cost). ava_compete: the winning code (or a tie), why
    it won, the verified bugs found, and the round-by-round history. Apply code changes only after the user agrees."""
    try:
        j = jobs()
        job = j.job(job_id)
        st = j.status(job_id)
    except JobError as e:
        return f"error: {e}"
    root = j.runs_dir / job_id
    head = f"Job {job_id} ({job['kind']}): {st.get('status')}"
    if st.get("running"):
        return head + " — still running; call ava_status with wait_seconds first."
    if job["kind"] == "ask":
        path = root / "answer.md"
        body = path.read_text() if path.is_file() else "No answer was written.\n\n" + st.get("recent_log", "")
        return f"{head}\n\n{body}"
    return f"{head}\n\n{_compete_result(root)}"


@server.tool()
async def ava_cancel(job_id: str) -> dict[str, Any]:
    """Stop a running job (like Ctrl-C: it saves its state; costs so far stay counted)."""
    try:
        return await jobs().cancel(job_id)
    except JobError as e:
        return _error(e)


@server.tool(annotations=READ_ONLY)
def ava_jobs() -> dict[str, Any]:
    """Recent jobs, newest first."""
    return {"jobs": jobs().list()}


def _compete_result(root: Path) -> str:
    from ava.compete import history_markdown
    from ava.models import RunState

    try:
        state = RunState.model_validate_json((root / "state.json").read_text())
    except (OSError, ValueError) as e:
        return f"The run has no readable state ({e})."
    comp = state.mode.get("competition") or {}
    w = comp.get("winner")
    out = [state.final_message or "(no final message)", ""]
    if state.best_candidate_id:
        cand = state.candidate(state.best_candidate_id)
        label = "Tied versions; this one is listed first only by a seeded tie-break" if w and w.get("tie") \
            else "Winning implementation"
        out += [f"## {label}: {cand.id}", "", "```python", cand.code.rstrip(), "```", ""]
    b = state.budget
    out += [f"Cost: ${b.usage_reported_usd:.4f} model cost, estimated bill ${b.billed_usd:.4f} (budget "
            f"${b.max_cost_usd:.2f}).",
            "Passing the competition's tests is evidence, not proof of correctness.", ""]
    out += history_markdown(state)
    return "\n".join(out)


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
