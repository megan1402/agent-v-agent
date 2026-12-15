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

## Log
- P0: setuptools build backend (no extra tool), editable install with `[dev]` extras.
