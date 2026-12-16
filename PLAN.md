# AVA expansion: repository assessment and implementation plan

Written 2026-12-17 (Phase 0 of the expansion brief). Status per feature is in [PROGRESS.md](PROGRESS.md),
and decisions to review are in [DECISIONS.md](DECISIONS.md). This document says what exists, what is
missing and in what order to build it. It distinguishes **implemented** from **planned** throughout.

---

## A. Current architecture (before this expansion)

| Layer | Module(s) | What it does |
|---|---|---|
| Interface | `cli.py` (`./ava`) | `run`, `resume`, `clarify`, `show`, `list`, `bench`. Exit codes encode the final state. |
| Configuration | `config.py`, `ava.toml` | TOML: roles (agents, adjudicator, synthesizer), each with its own provider:model; OpenAI-compatible providers; prices; budget; sandbox limits. Keys come from env or the git-ignored `.env` (tiny stdlib parser). |
| Task | `tasks.py`, `examples/<task>/task.toml` | One Python function: description, signature, trusted examples, optional trusted `input_validator` / `output_checker`. |
| Orchestration | `orchestrator.py` | Explicit state machine with a transition table. `state.json` is saved after every state, so a run resumes after Ctrl-C, a crash or a question. |
| Stage handlers | `stages.py`, `stages_loop.py`, `workflows.py` | INTAKE → GENERATE → ATTACK → EXECUTE → ADJUDICATE (→ AWAITING_CLARIFICATION → REVISE_SPEC) → EVALUATE → SYNTHESIZE → VERIFY → VERIFY_ATTACK → … → REPAIR (≤ 3) → DONE / DONE_WITH_FAILURES / BUDGET_EXHAUSTED / FAILED / CANCELLED. Benchmark baselines are modes of the same handlers. |
| Agents | `agents/calls.py`, `agents/prompts.py`, `agents/roles.py` | Agent steps return structured data only (Pydantic schemas); they never run code or touch state. Roles change priorities (builder / skeptic / optimizer); every agent solves, writes black-box tests and attacks. |
| LLM layer | `llm.py`, `budget.py` | Worst-case budget reservation → provider → settle with reported usage → schema validation → one retry. Concurrent calls cannot jointly overspend. |
| Providers | `providers/` | `mock` (fixtures), `anthropic` (SDK), `openai_compat` (DeepSeek, Gemini, Groq; stdlib `urllib`). Mixed providers per role already work. |
| Test validity | `adjudication.py` | Layers: trusted examples (never overruled) → deterministic checks (arity, input validator, output type) → blinded LLM adjudicator (never sees author, target or results) → probe investigation → independent cross-check. Every test carries a trust level. |
| Execution | `execution/` | Docker: no network, read-only root, `--cap-drop ALL`, no-new-privileges, non-root, pids/memory/CPU limits, **no environment variables**. A fresh interpreter per test; nonce-framed results; pass/fail decided on the host. Unsafe local runner only with `--unsafe-local`. |
| Evaluation | `evaluation.py`, `synthesis.py` | Dedup, versioned suites, ranking, regression checks (a change that regresses is never accepted), failure clusters, informational offense/defense scores. |
| Reporting | `report.py`, `store.py` | Terminal summary + `report.md`; the run folder is the source of truth (specs, suites, candidates, every prompt and response, results). |
| Research | `bench/` | HumanEval+ Mini; B1–B4 natural workflows and C1–C4 budget-matched ones; the hidden tests sit behind an import boundary; bootstrap CIs; SQLite index. |
| Tests | `tests/` (142 tests) | Mock providers, a local runner and real Docker; crash/resume injection; ruff clean. |

## B. Requirements in the brief vs. what exists

**Implemented**, **Partial** or **Missing** *before* tonight's work. Tonight's changes are in section E.

| Brief § | Requirement | Status | Notes |
|---|---|---|---|
| 4.1 | Independent mode | Implemented | B3/C3 workflows (`multi_select`, `multi_sample`) |
| 4.2 | Adversarial mode | Implemented | Default pipeline (B4/C4) |
| 4.3 | Collaborative mode | Missing | Only the synthesizer combines candidates; agents never exchange proposals |
| 4.4 | Hybrid mode | Partial | Independent → attack → validate → execute → synthesize → verify exists; collaborative conflict resolution between agents is missing |
| 4.5 | Bug-hunt mode | Missing | Pipeline assumed ≥ 2 agent-written candidates |
| 4.6 | Review and repair | Partial | Repair + regression-checked VERIFY exist, but only for agent-written code |
| 5 | Evidence-backed findings; test validation | Partial | Validation layers exist (deterministic + blinded LLM + cross-check); no structured *finding* objects; no flakiness check |
| 6 | Finding classification | Missing | Test statuses exist (accepted / rejected / ambiguous / unresolved); no bug/ambiguity/invalid categories |
| 7 | Collaborative conflict resolution | Missing | Conflicts are implicit (test statuses, clarification questions) |
| 8 | Structured shared workspace | Partial | `state.json` is a structured, traceable workspace (tests, adjudications, results, candidates, decisions), but agents get prompts, not a workspace view, and there are no conflict records |
| 9 | Configurable roles and counts | Partial | Any number of agents via `ava.toml` + `--agents`; roles are fixed sets (solver+attacker per agent; adjudicator = validator/judge; synthesizer = repairer) |
| 10 | BYOK, mixed providers | Partial | Anthropic, DeepSeek, Gemini, Groq; mixing per role works; OpenAI/OpenRouter would work through `openai_compat`; Ollama needs http://localhost (currently refused: https only) |
| 11 | Unified config | Partial | TOML (`ava.toml`), validated before running; no per-project config next to user code; no presets |
| 12 | Budget management | Implemented (core) | Collective reservation ledger, tokens + USD, per stage/agent; missing wall-clock timeout and presets |
| 13 | Secure execution | Implemented (for its threat model) | See SECURITY.md; Docker is not a boundary against a determined attacker |
| 14 | CLI | Partial | `run/resume/clarify/show/list/bench`; no `hunt/verify/repair/init/report` |
| 15 | MCP server | Missing | The resumable run folder + state machine is a good base for a job model |
| 16 | GitHub Actions | Missing | Needs non-interactive mode (exists), JSON output (missing), changed-function detection (missing) |
| 17 | Repository-aware verification | Missing | Single function, stdlib-only sandbox |
| 18 | Reporting | Partial | `report.md` + terminal; no machine-readable findings |
| 19 | Research framework | Implemented | B1–B4 / C1–C4, held-out scoring, budget matching; new strategies (E4 collaborative, E6 hybrid) not yet |

## C. Gap analysis and architectural limits

1. **Scope is one stateless function.** The harness calls one function per test with JSON-encodable
   arguments and compares the return value. Classes, stateful objects (the cache TTL/LRU example in
   brief §7), I/O and multi-file code cannot be expressed. Supporting them needs a new test kind
   (a *scenario*: a sequence of calls on an object, with per-step oracles) in the harness, the judge and
   the LLM schemas. This is the largest single limit and it affects bug-hunt usefulness on real code.
2. **The pipeline assumed agent-written candidates.** Bug-hunt needs a fixed, external candidate
   (the developer's code) with zero generation. *Addressed tonight* as a workflow mode (section E).
3. **Requirements source for existing code.** For a task, the spec is authored. For existing code the
   only requirements are the docstring, doctest examples and whatever the developer adds. Code must
   never be treated as its own spec (circular). Thin docstrings will mostly produce *ambiguities*,
   which is correct behaviour but must be explained to users.
4. **No finding objects.** Reports are test matrices. CLI, MCP and GitHub Actions all need one
   structured, machine-readable finding format. *Addressed tonight* (`findings.json`).
5. **Conflicts are implicit.** Disagreements live in test statuses and clarification questions. A
   conflict record (brief §8) should be derived from these, not a parallel system, or the two drift.
6. **Roles are fixed per agent.** Every agent solves + tests + attacks. Making roles a list per agent
   (solver / attacker / collaborator) is mostly config + dispatch; the adjudicator already is the
   validator and the synthesizer already is the repairer.
7. **Sandbox is stdlib-only.** Third-party imports fail. Dependency installation would need network
   during image build, a lockfile policy and a per-project image cache.
8. **No job model.** MCP needs non-blocking jobs. The run folder + `state.json` + `resume` already give
   job id, status and resumability; a thin job runner (background process + status file) fits.
9. **Ollama/local servers** are http, which the provider refuses (https only, deliberately). An
   explicit `allow_http_localhost` opt-in would keep the guarantee for remote hosts.
10. **Backward compatibility hazards:** `state.json` of old runs must still load (only additive model
    changes); the meaning of B1–B4/C1–C4 must not change; `task.toml` format must stay valid.

## D. Implementation plan (adapted to this repository)

Each phase ends with mock-only tests and a PROGRESS.md entry. No paid calls, no commits.

| Phase | Content | Reuses | Status |
|---|---|---|---|
| 0 | This assessment; baseline (142 tests passing) | | **done** |
| 1 | **Bug-hunt MVP**: `ava hunt FILE --function NAME`; requirements from docstring + doctest examples (+ optional `--spec`); target = fixed candidate; agents write black-box tests (from the spec only) and attack tests (seeing the code); full validation stack; cross-check of every accepted test the target fails; re-execution to detect flaky failures; **structured findings** in 7 categories; `findings.json`; `repro_test.py` (runnable counterexamples); optional `--repair` (repair → regression-checked VERIFY; original file never modified; `repaired.py` + `repair.diff`) | adjudication, execution, VERIFY, run folder, clarify/resume | **implemented tonight** (see E) |
| 2 | Config: roles as lists per agent, presets (quick / standard / deep), wall-clock timeout, `ava init` writing a commented config, `allow_http_localhost` for Ollama | config.py | planned |
| 3 | Conflict records derived from the run state (tests in dispute, cross-check disagreements, candidate disagreements on probes) + bounded two-agent resolution: each agent proposes a resolution with evidence, the other critiques, the result must pass trusted + accepted tests and is kept only without regression (best validated candidate preserved) | VERIFY, regression check, clarification flow | planned |
| 4 | Hybrid mode as a workflow (independent → attack → validate → resolve conflicts → repair → revalidate) | phases 1–3 | planned |
| 5 | Experiments E-series next to B/C (collaborative-only, hybrid), budget-matched; bug-detection precision/recall on seeded bugs (mutants of HumanEval references give ground truth) | bench/ | planned |
| 6 | Hardening: scenario tests for stateful code, gVisor option, cancellation of in-flight calls, cost per verified bug | execution/ | planned |
| 7 | MCP server (job-based: start → job id → status → findings → clarify → cancel), thin over the CLI's engine | run folder, findings.json | planned (needs the `mcp` dependency: to be justified in DECISIONS.md) |
| 8 | Repository-aware: changed-function detection from `git diff`, existing-test discovery, context extraction | | planned |
| 9 | GitHub Action, report-only, `pull_request` trigger only (never `pull_request_target` with untrusted code), secrets via repository secrets, job summary + findings artifact | findings.json, non-interactive | planned |
| 10 | Packaging and docs | | planned |

## E. What was done tonight (Phase 1)

See PROGRESS.md "P9 Bug-hunt MVP" for evidence per criterion. In short:

- `ava hunt path/to/file.py --function name [--spec notes.md] [--repair] [--mock] [--non-interactive]`
- New workflow mode `hunt` of the same orchestrator: no new states or transitions, so resume, clarify,
  budget and the sandbox work unchanged (see DECISIONS.md for every choice made without asking).
- Seven finding categories with the evidence behind each; an independent cross-check of every claim the
  code fails; a deterministic verbatim-quote check; a re-run of each failure to catch flaky results.
- `findings.json`, `repro_test.py`, `repaired.py` / `repair.diff` in the run folder; a findings section
  in `report.md` and the terminal summary.
- Example: `examples/bughunt/durations.py` (a realistic buggy parser) with mock fixtures, so the whole
  flow runs offline for free: `./ava hunt examples/bughunt/durations.py --mock --non-interactive --repair`.

## F. Open questions for you (nothing blocks; defaults chosen and listed in DECISIONS.md)

1. **When is a bug "confirmed"?** Tonight's rule: a trusted example fails, or a developer answer
   settles it, or (the adjudicator accepted with high confidence **and** an independent cross-check
   derived the same expected behaviour **and** the quoted requirement is found verbatim in the
   spec **and** the failure reproduced on a second run). Anything weaker is a *potential* bug.
   Stricter or looser?
2. **Stateful code** (classes, caches): worth building scenario tests next (phase 6 moved earlier), since
   most real code is not a pure function?
3. **MCP dependency**: OK to add the official `mcp` Python package when we get there?
4. **Third-party imports in hunted code**: refuse (tonight's behaviour) or build per-project sandbox images?
