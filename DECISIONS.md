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

## Log
- P0: setuptools build backend (no extra tool), editable install with `[dev]` extras.
