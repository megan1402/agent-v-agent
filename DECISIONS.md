# DECISIONS

## Review these
- **`src/` layout** — the spec asks for both a `./ava` wrapper file and an `ava/` package at the repo root; a directory cannot hold both, so the package lives in `src/ava/`.
- **Python 3.13 for the venv** — bootstrap prefers python3.13, then 3.12; the sandbox image is 3.12. Both satisfy 3.12+.

- **Default model `claude-opus-5-5` for every role** — placeholder from the current Anthropic model table; confirm it (ava validates with one tiny call before real runs). Builder/skeptic use `effort = "low"`, adjudicator/synthesizer `"medium"` to keep cost down.
- **Prices in ava.toml** (Opus 5.5 $4/$20, Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50 per MTok) — taken from the bundled Claude API reference (cached 2026-11-03); verify current prices. Cache-read tokens are priced at the full input rate (conservative over-estimate).
- **Arbitrary JSON values travel as strings in LLM schemas** (`args_json`, `expected_json`) — keeps schemas strict-mode compatible; parsed and validated on our side.
- **Deterministic test checks run at intake (before execution)** as well as in ADJUDICATE — they use only trusted code/rules, and this avoids executing inputs the validator already rejects. The LLM adjudicator still never sees execution results.
- **VERIFY replaces the best on a tie** — the spec says "ranks at least as high"; the general ranking keeps the incumbent on ties.
- **Per-test timeout = `performance.max_ms_per_call` when set, else 2 s; child memory 192 MB (container 256 MB); recursion limit 3000.**
- **Strict value comparison** — `True != 1`, `3 != 3.0` unless `float_tolerance` is set.
- **Checker/validator call convention** — `validator(input)` and `checker(input, output)` where `input = {"args": [...], "kwargs": {...}}`.
- **Audit-hook guard in the child** (blocks network, fork/exec, ctypes, writes outside the per-test dir, reads outside the Python install) — defense in depth in both runners; not a boundary.
- **Docker base image** `python:3.12-slim`, digest at build time: `python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`.

- **Candidates rejected in VERIFY are not eligible to become best by later re-ranking** — otherwise a re-evaluation could silently reintroduce a candidate rejected for a regression. They stay evaluated and visible in the report.
- **Failure-cluster message normalization** — lowercase, quoted strings -> `<s>`, numbers -> `#`, first 40 chars. Coarse on purpose (heuristic; never "unique bugs").
- **Cross-check framing** — for exact/raises tests the second adjudication does NOT see the oracle (it derives the behaviour independently and ava compares); for property/checker tests it sees the oracle and judges validity.
- **Adjudication batch size 12; shuffle seed = run id + spec version + #tests** — reproducible shuffles.

- **Crash recovery granularity is one state** — state.json is saved after every state; a handler interrupted mid-way is re-run on resume. Its partial side effects are harmless: candidate files are rewritten, prompt files may be overwritten with the re-run's numbering, and results.jsonl (an append-only log) may hold duplicate lines. state.json is the source of truth.
- **Answering a spec-conflict question with "the description is correct" drops that trusted example in the next spec version** — the user's own decision; trusted tests are never dropped otherwise.

- **Benchmark dataset: EvalPlus HumanEval+ *Mini* v0.1.10 (Apache-2.0)** — ~14 hidden tests per task (base + a coverage-preserving subset of plus inputs) instead of ~1000, so scoring every run through the sandbox is affordable. Not committed (bench/data is git-ignored); README gives the download command. MBPP+ v0.2.0 is also downloadable (checked) but not wired in.
- **Task subset = first N tasks in dataset order** that have >= 1 parseable docstring example and no task-specific checker (HumanEval/32 excluded). Deterministic, identical for all configurations.
- **Docstring examples become the task's trusted tests** — they are part of the public prompt. Hidden = EvalPlus base + plus inputs; expected values come from running the reference solution in the same sandbox. Floats compared with tolerance 1e-6.
- **Held-out code lives in `src/ava/bench/heldout/`** (not a top-level `bench/heldout/` package) because of the src layout; the import-boundary test guards `ava.bench` / `heldout` imports statically and at runtime.
- **Baselines are workflow modes of the same orchestrator** (`mode["workflow"]`), adding three transition edges (GENERATE->EXECUTE, EVALUATE->GENERATE, EVALUATE->REPAIR_CANDIDATES). Baseline tests are accepted with no adjudicator (trust `self_accepted`, deterministic layer still applies); probes are ignored; no questions.
- **B3 / C3 use builder + skeptic**, the same agents as B4/C4; B1/B2/C1/C2 use the builder only.
- **C1-C3 budget rule** — target = C4's mean actual tokens per run over the same task set. A round starts only if `used + average-per-round <= target`; a hard cap of target x 1.15 + two worst-case reservations stops runaway use. The summary prints each C config's ratio and marks anything outside +-15% as not budget-comparable. C2 with all its tests passing writes more tests instead of stopping.
- **Adjudicator precision/recall** — positive = accepted; ground truth = the reference solution, run WITH the dataset's input-contract asserts, passes the (exact/raises) test (so a test on an out-of-contract input is invalid even if the bare reference happens to match it; found by the Docker proof run). Pooled per configuration. Baselines report the same number for their no-adjudicator acceptance.
- **Real-money bench requires `--confirm-spend`** and prints the worst-case total first.
- **Default providers are DeepSeek (builder, synthesizer), Gemini (skeptic) and Groq (adjudicator), not Anthropic** — requested by the user (2026-12-16), who has no Anthropic key. One role per provider keeps attacker, attacked and judge independent. Model IDs and DeepSeek/Gemini prices from the providers' pages on 2026-12-16 (DeepSeek peak price; Gemini's 2027 price, the higher one); Groq prices from third-party trackers because groq.com/pricing lists none. Verify all before a real run.
- **One OpenAI-compatible provider for all three, using stdlib `urllib`** — no new dependency (the `openai` package would be one; `anthropic` ships `httpx2`, not `httpx`, and relying on a transitive package is fragile). Retries 429/5xx/connection errors twice. Missing `usage` is charged as the worst case.
- **Structured output defaults: `json_object` + schema in the prompt** for DeepSeek and Groq (documented), **prompt-only for Gemini** (its OpenAI-compatible endpoint doesn't document `json_object`; forum reports say `json_schema` is sometimes ignored). Strict `json_schema` is opt-in per provider/role. The existing validation retry catches bad JSON.
- **`reasoning_effort` and `temperature` are not sent** to these providers unless a role opts in via `capabilities`, since support differs per model.

- **Bug hunt is a workflow mode (`mode["workflow"] = "hunt"`) of the same orchestrator, with no new states
  or transitions.** It reuses the adjudication stack, sandbox, clarification flow, VERIFY and resume. The
  developer's code is a fixed candidate `target` (new `Candidate.origin` value, so old `state.json` files
  still load). (2026-12-17)
- **Requirements for existing code = docstring + its doctest examples + optional `--spec` notes. Never the
  code.** Doctest examples that are a single call with literal arguments and a literal result (or a
  traceback) become trusted tests; other examples are skipped and listed. A missing docstring is stated
  in the spec, so the adjudicator asks instead of guessing.
- **In a hunt, every accepted LLM test the target fails is cross-checked** (the adversarial pipeline only
  cross-checks tests that every candidate fails). With one candidate, its failures are exactly the claims.
- **"Confirmed bug" rule** (revised 2026-12-17 after your answer): fails a trusted example, OR a test
  covered by a clarification the developer answered, OR all four of: adjudicator accepted with high
  confidence; an independent cross-check agreed; the requirement is **grounded in the written spec**; and
  the failure reproduced on a second sandbox run. Grounded = *explicit* (the quoted clause appears
  verbatim: whitespace/case-insensitive, at least 12 characters) or *derived* (every premise appears
  verbatim AND a derivation is written down; the logic itself is checked by the independent cross-check,
  not by string matching). *Inferred* requirements are never grounded. Otherwise "potential bug", and
  the finding lists the missing conditions. A verdict without grounding fields (older runs) falls back
  to the verbatim-quote check.
- **Grounding is asked for only in hunts** (`GroundedVerdict` schema, a hook defaulting to off): the
  benchmark adjudicator prompt and schema are unchanged, so B1-B4/C1-C4 results stay comparable. A
  grounded reply missing the fields counts as *inferred* (the conservative default).
- **Hunt repairs must fix something**: VERIFY in a hunt requires passing at least one mandatory test the
  repaired version fails, plus no regressions (a hook, `replacement_rule`; the adversarial pipeline keeps
  its rule). A partial fix is accepted; each finding says whether it was fixed.
- **`ava repro <run>`** re-runs findings in the sandbox against the file as it is now (default),
  `--file`, or `--repaired`. Read-only on the run. It checks bug, potential-bug and performance findings.
- **Requirement sources**: the hunt spec is built from labelled `RequirementSource`s (`docstring`, `notes`
  today; `--spec` is repeatable); `>>>` examples in any source become trusted tests, deduplicated by id;
  provenance (kind, label, size, sha256) goes into `findings.json`. Unknown kinds are refused.
- **`ava build` (plain request)**: the request is the spec, verbatim (a `prompt` requirement source; its
  `>>>` examples are trusted tests). Only the interface is drafted by an LLM (first configured agent, one
  call at INTAKE, after the model checks; validated schema so a bad draft gets one retry, then the run fails
  before any other spend). The draft is labelled in the spec as AVA's choice. The workflow is the
  unchanged adversarial pipeline (`mode["build"]` marks it; a separate workflow name would have made the
  benchmark code treat it as a baseline). Not an extra state: drafting is part of INTAKE, so the
  transition table and resume are untouched; the interface is drafted once and survives a resume.
- **Drafted parameter types are the input domain** (`TaskSpec.enforce_param_types`, set only for builds):
  a test whose argument does not fit its annotation is rejected deterministically. Found with the mock
  build: without a hand-written `input_validator`, a `parse_duration(None)` test was accepted and decided
  between candidates. Off by default, so benchmark tasks keep their semantics.
- **Build output**: always `solution.py` in the run folder; `--output` only on DONE (every mandatory test
  passed) and never over a file that existed at the start (refused up front) or appeared meanwhile,
  unless `--force`.
- **Benchmark total limit** (`ava bench --max-total`, 2026-12-18, after you stopped a run whose worst case
  was $7.50): runs are sequential and a run never commits more than its cap (settled spend + calls in
  flight), so starting a run only when `spent + cap <= limit` makes the limit hard. Skipped runs are
  reported in `summary.md`. A cap smaller than one call's worst case (max_tokens x output price) is
  refused up front; with mock prices this caught a $0.05 cap that made every run end before its first call.
- **`config.run_roles`** is the one place that lists the roles a run calls (agents from config + the service
  roles); the bench runner keeps its own list (experiment code left untouched).
- **Flakiness check**: each failing mandatory test is re-run once on the target in a fresh sandbox; a
  different status/exception/output makes the finding "unverified", not a bug.
- **Timeouts and resource limits are "performance concerns"** (severity medium), not bugs, even though an
  infinite loop is a correctness problem; the category says what was measured. Severity is a heuristic:
  crash or wrong result = high (confirmed) / high-or-medium (potential).
- **One finding per failing test, not per "unique bug"**: grouping by failure signature merged distinct
  bugs in testing (a trailing-newline bug and a duplicate-unit bug both look like "expected ValueError
  to be raised"). Duplicate tests are already merged by id with co-discoverers.
- **Probes in a hunt are observations, not findings**: with one candidate there is nothing to disagree
  with, so they're reported as recorded behaviour.
- **Hunt repair (`--repair`) revalidates by re-execution only, no second attack round** (MVP cost
  control; planned as part of a "deep" preset). It is accepted only through the existing
  regression-checked VERIFY. Up to `max_repair_iterations` attempts.
- **Target restrictions**: top-level, non-async function; module <= 200 KB; only standard-library imports
  (checked with `ast` + `sys.stdlib_module_names` before anything runs). A sandbox preflight imports the
  module once before any LLM call, so a module that fails at import costs nothing.
- **`ava hunt` accepts one agent** (`--agents builder`), unlike `ava run` (needs 2 candidates).
- **Exit codes reuse the state mapping**: DONE (0) = the target passes every mandatory test;
  DONE_WITH_FAILURES (1) = it fails at least one (bugs or performance concerns), even if a repair was
  accepted. Ambiguities alone do not fail the run.
- **`repro_test.py` sets `sys.dont_write_bytecode`** so running it leaves no `__pycache__` next to the user's
  file; it uses strict equality (as the judge does: `True != 1`, `3 != 3.0`).

## Log
- P0: setuptools build backend (no extra tool), editable install with `[dev]` extras.
- P9 (2026-12-17): bug-hunt mode; mock-only development, no paid calls, nothing committed.
- Phase 1 (2026-12-18): iterative competition (`ava compete`), mock models only, nothing committed, no paid calls.

## Competition (Phase 1, 2026-12-18)
- **New module `compete.py`, not `workflows.py`/`stages_loop.py`.** `CompeteStages` sits in the stage chain
  between `WorkflowStages` and `HuntStages` and handles only `workflow == "compete"`, so every other workflow
  runs unchanged code. One transition added: `EVALUATE -> ATTACK`. REVISE reuses `REPAIR_CANDIDATES`.
- **The competition ends after an attack round**, so every final version has been attacked at least once.
  `max_rounds` counts attack rounds; a revision phase sits between consecutive rounds.
- **Only active versions are executed** (`cand_ids()` = current versions + revisions awaiting their
  regression decision). Older versions keep their recorded results and are never re-run on later tests.
- **Regression = fails an accepted test its parent passed**, decided right after the revision runs, before
  the next attack. `reject` (default) keeps the parent current and tells the owner next time; `accept` adopts
  it. Either way it counts as one regression in the winner ranking.
- **Stop rules:** converged (no verified failure against any current version), stalled (no revision adopted
  and no new verified failure), no progress (`patience` revision phases without an adopted fix; default 2,
  so one quiet phase is tolerated), max rounds, and two affordability checks before each new round (every
  agent's worst-case turn must fit its equal share, and the run must afford all turns plus adjudication).
  Stopping for everyone avoids giving some agents a turn the others cannot have.
- **Equal shares are hard caps in `Budget.reserve`** (`agent_caps_usd`, default 70% of the run budget split
  equally; the rest covers adjudication). Equal `max_tokens` = the smallest configured among the competitors.
- **Model settings are stored in the run** (`mode.model_overrides`) and reapplied on resume, so a resumed
  homogeneous run does not silently fall back to per-agent models.
- **Neutral role `competitor`**: one system prompt for all competitors; role flavours are off in competitions.
- **Revision prompt** shows at most 15 verified failures (args, expected, observed, the requirement quoted by
  the validated test) and, after a rejected revision, the tests it broke. It never contains other agents'
  code, test authors, targets or rationales (tested).
- **Competitions run non-interactively** in Phase 1: ambiguous tests are excluded, never asked, because a spec
  revision mid-competition would need its own fairness rules.
- **Sandbox time** is measured as wall time around each execution batch, because per-test `duration_ms`
  measures only the call inside the child process.

## Reliability after the first real smoke run (2026-12-18)

Run 20261218-180523_semver_compare ($0.12) showed three mechanism faults; all are now reproduced by mock tests
(tests/test_p12_reliability.py). No new dependencies.

- **Rate limits**: 429/503/5xx are retried up to `max_retries` (default 4) per provider, waiting what the provider
  asks (Retry-After header or "try again in 16.0575s"), else 2, 4, 8, 16s; no single wait exceeds
  `max_retry_wait_s` (60s), and a longer requested wait fails the call at once. A 429/503 is treated as not billed;
  a connection error, other 5xx or unreadable reply has unknown billing and is charged at its worst case
  (`unconfirmed_usd`), which counts against every limit.
- **No verdict is not ambiguity**: a test whose adjudication call failed (or that the reply left out) is UNRESOLVED
  with `unresolved_reason` "no verdict: ...", and in a competition it is sent to the adjudicator once more. Every
  unresolved test records a reason.
- **Incomplete rounds**: a round with a failed attack (or solve/black-box) call or tests without a verdict can never
  count as converged or stalled; a revision phase with failed calls never counts as "no improvement". A round with
  no usable attack evidence stops the run as `infrastructure`, which is reported as not convergence.
- **Attack cost, not more tokens**: in the smoke run ~87% of a successful attack's output was reasoning (8,064 of
  9,244 tokens for 10 tests). Attacks now have their own limits (`[competition.attack]`: max_tokens, effort,
  max_tests; same for solve/blackbox/revise), set to 12,000 / low / 5, with a prompt that asks for the most likely
  breaking inputs rather than exhaustive tracing. DeepSeek accepts `reasoning_effort` (none/low/high/max) and does not
  support json_schema output, so structured outputs cannot reduce reasoning there. A truncated reply is retried once
  asking for brevity at the same limit. Reasoning tokens are recorded when the API reports them.
- **next_cron_time** replaces semver_compare (all three DeepSeek solutions were already correct: no revisions were
  exercised). Its reference implementation and 155 hidden tests are in `examples/next_cron_time/hidden/`, never shown
  to agents, and agree with an independently written brute-force oracle on 5,155 cases.
  `scripts/score_hidden.py` scores every version of a run on them afterwards ($0, diagnostic only).
- **Model cost vs bill** (2026-12-18): `usage_reported_usd` stays the model cost at list price for every call; it is
  what budgets, equal shares and benchmark comparisons use. New `billed_usd` is the estimated money charged:
  the same for paid providers, $0 for a provider marked `free_tier = true` (to be set only after checking the key's
  project tier in AI Studio). A free tier therefore never makes a configuration look cheaper in comparisons.
- **Unreported output is charged**: tokens in `total_tokens` but not in `completion_tokens` count as output, and a
  reply stopped by `max_tokens` is charged the whole limit if it reports less (a real Gemini reply hit the 12,000
  limit while reporting 477 tokens). The provider's raw usage object is kept in each prompt record.

## MCP dependency (2026-12-19)

- **Added `mcp` (the official Model Context Protocol Python SDK) as an optional dependency (`pip install -e
  .[mcp]`).** Reason: the owner's chosen path is to use AVA inside GitHub Copilot Chat through MCP. The protocol
  has several revisions (2024-11-05 … 2026-07-28) and VS Code negotiates the version at startup; hand-writing the
  JSON-RPC layer would mean tracking those revisions ourselves. The official SDK does that, and nothing else in
  AVA imports it: only `ava.mcp_server`. The core engine keeps its four runtime dependencies.
- The MCP server never offers the unsafe local runner (a model chooses tool arguments; the sandbox decision stays
  with the person). Paid jobs need an explicit budget, capped by `AVA_MCP_MAX_BUDGET_USD` (default $1.00).

## Judge moved to DeepSeek V4 Pro (2026-12-20)

- **The adjudicator/judge is `deepseek:deepseek-v4-pro`, no longer `groq:openai/gpt-oss-120b`** (replaces the Groq part
  of the 2026-12-16 default). Reason: the first real `ask` that reached synthesis (run 20261220-210946_ask) lost its
  final answer to HTTP 413: Groq's free tier allows 8,000 tokens per minute and the request needed 9,166. The old judge
  was also the same model as the optional optimizer. Trade-offs: the judge now shares a provider with the builder, and
  it costs more ($1.32 / $3.96 per million tokens instead of $0.15 / $0.60). It applies to every workflow.

## Models are named after themselves (2026-12-20)

- **Agents in `ava.toml` are `deepseek`, `gemini`, `gpt_oss`, `gpt_oss_small` and `claude`** instead of `builder`,
  `skeptic` and `optimizer`: in `ask` and `compete` every model gets the same instructions, so the old names suggested a
  difference that did not exist. The roles with those names remain (`role = ...`; used by run, build and hunt).
- **Mock runs use separate demo players** (`builder`, `skeptic`, `optimizer`; `DEMO_PLAYERS` in `config.py`). Their
  answers are scripted, with deliberate bugs, so they must not appear under a real model's name.
- **Benchmark configurations take the first one or two `default_agents`** instead of fixed names, and create providers
  only for the models that run, so a configured model without an API key does not matter.
- Runs from before this change keep the old names; an unfinished real one cannot be resumed.
