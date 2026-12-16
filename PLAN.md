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

## F. Your answers (2026-12-17) and what was done with them

| Your direction | Done now | Deferred (and why it is safe to defer) |
|---|---|---|
| Conservative "confirmed", but allow justified derivations | Hunt adjudications record `requirement_basis` explicit / derived / inferred. *Derived* counts only if every premise appears **verbatim** in the spec and the derivation is written down; the logic is checked by the independent cross-check. *Inferred* stays potential. The benchmark adjudicator prompt is unchanged. | – |
| Repairs must fix the targeted bug | In a hunt, VERIFY accepts a repair only if it passes ≥ 1 mandatory test the repaired version fails, **and** regresses nothing. A "repair" that changes nothing observable is rejected. Each finding says whether the accepted repair fixed it. | Requiring *all* targeted failures fixed: a partial fix is still progress and is reported per finding |
| Sandboxed reproduction | `ava repro <run>` re-runs the findings' tests in Docker against the file as it is now (after your fix), `--file other.py`, or `--repaired`. It never writes to the run. `repro_test.py` stays as an optional host-side file, clearly labelled. | – |
| Requirement sources beyond the docstring | `RequirementSource(kind, label, text)`: the spec is built from a list of labelled sources, whose `>>>` examples become trusted tests (deduplicated); provenance goes into `findings.json`. Today: `docstring`, `notes` (`--spec`, repeatable). | Kinds `tests`, `docs`, `prompt`, `issue`, `pull_request`: each needs only an extractor that produces this shape (existing tests need a converter to trusted tests; issue/PR text needs the GitHub integration) |
| No hardcoded agents/roles/providers | One function (`config.run_roles`) now decides which roles a run calls; agents are any number of names from config, each with its own provider:model | Roles as lists per agent (solver/attacker/collaborator); see G3 |
| MCP optional and thin | – | `ava[mcp]` extra; needs `ava.api` first (G6) |
| Third-party deps later, separate install from execution | – | See G2 |
| Preserve experiments | Every new behaviour is a hook whose default is the old behaviour (grounding off, the original VERIFY rule); a test checks the benchmark adjudicator prompt is unchanged | – |

## G. Architecture review: what blocks the roadmap, refactor now vs. later

**G1. Stateful code, classes, several functions: feasible without restructuring the engine.**
The state machine, adjudication flow, budget, store, suites, ranking, regression checks and finding
categories treat a test as *(id, input, oracle) → status*; none of them knows what the input means. The
pure-function assumption lives in seven places:

| Place | Assumption |
|---|---|
| `TaskSpec.function_name` / `signature` | one entry point |
| `TestInput {args, kwargs}` | one call |
| `harness.child_main` | `getattr(module, function)(*args, **kwargs)`, one outcome |
| `judge.judge` | one oracle applied to one value |
| `adjudication.arity_ok` / `fits_type` | checks against the one signature |
| LLM schema `GenTest` (`args_json`, `kwargs_json`) | one call per test |
| `findings.call_text` / `repro_source` | renders one call |

Proposed design (not built): an optional `steps` list on `TestInput`, where each step is constructor / method /
function, with name, args, kwargs and its own oracle. Specs gain `entry_points` (functions, a class and its
public methods), with today's `function_name` + `signature` as the one-function special case, so old
tasks, runs and the benchmark keep working. The child runs all steps in one fresh interpreter and reports
one raw outcome per step; the judge applies each step's oracle and the first failing step decides the status.
Test ids already hash whatever the input is. Estimate: those seven places only, no orchestrator
change. **Decision: implement after the evaluation (H). Rule meanwhile: no new code outside those seven
places may assume a single call.**
Multi-file: the workspace is already a directory, mounted file-by-file; it becomes a read-only tree mount
plus an import root. This is defined later, with repository-aware verification.

**G2. Third-party dependencies.** `DockerRunner(image=...)` is already a parameter; only `select_runner`
pins the default image. Plan: a separate `ava env build` step installs a project's **locked** dependencies
into an image tagged by the lockfile hash, with network, as an explicit developer action (installing from
source distributions runs their build code, so this step is trusted by definition). Untrusted code then runs
in that image with `--network none` exactly as today. Nothing needs refactoring now.

**G3. Roles.** Agents and providers are configuration. What is still fixed: exactly one adjudicator and one
synthesizer, and every agent does every competitor task (solve, black-box tests, attack). Collaborative
resolution needs "which agents do task X". Plan: `roles = ["solver", "attacker"]` per agent in `ava.toml`,
defaulting to all, which is today's behaviour. **Do this at the start of phase 3, not before:** without a
consumer it would be speculative.

**G4. Shared workspace and conflicts.** `state.json` already holds every test, adjudication, result,
candidate and decision with history. Conflict records should be a **derived view** (a pure function
`RunState → list[Conflict]`), plus a small persisted list of resolution attempts. A second mutable store
would drift from the first. No refactor now.

**G5. Budget.** The collective reservation ledger covers concurrent agents. Missing: a wall-clock timeout
and presets. Small, phase 2.

**G6. One engine for the CLI, MCP and GitHub Actions: the one refactor needed before MCP.** `cli.py` mixes
terminal I/O with engine calls (`_drive`, `hunt`, `repro`). Before MCP, extract `ava.api`
(`start_hunt`, `resume`, `status`, `findings`, `clarify`, `cancel`, `reproduce`) that returns data and does
no printing. Then the CLI, the MCP server and the Action all call it. About 150 lines, done at the start of
phase 7.

**G7. Things that are fine as they are:** provider abstraction (mixing per role works; OpenAI/OpenRouter
fit `openai_compat`); sandbox isolation for the stated threat model; the run folder as source of truth;
the explicit transition table.

## H. Proposed real-model evaluation of bug-hunt mode (needs your approval before any spend)

**Question:** does `ava hunt` find real bugs, how often does it cry wolf, and what does that cost in time and
money? Answered before expanding scope.

**Corpus (30 hunts):** 10 HumanEval+ tasks (the benchmark's existing subset). For each:
- the **correct** reference solution, as a module whose docstring is the task prompt (its `>>>` examples
  become trusted tests);
- **2 mutants** with one seeded bug each: off-by-one, wrong comparison or operator, dropped condition, wrong
  boundary. They are generated deterministically, and a mutant is kept only if it passes the docstring
  examples (the bug isn't trivially visible) but fails at least one hidden EvalPlus test (it really is a bug).

The hidden tests are used only for scoring, behind the existing import boundary.

**Ground truth per finding:** a finding is a *true positive* if the reference solution passes the
finding's test (the claimed expected behaviour is right) and the target fails it. On a correct reference,
every bug finding is a *false positive*. I'd list those for you to inspect, since some may be real docstring
gaps.

**Metrics:**
- detection rate: buggy targets with ≥ 1 true-positive *confirmed* finding, and with confirmed+potential
- precision of *confirmed* vs. *potential* (tests whether the categories mean anything)
- false-positive rate on correct code
- invalid-claim rate
- latency per hunt
- cost per hunt and per true bug found

**Setup:** current default models (DeepSeek builder, Gemini skeptic, Groq adjudicator), `--non-interactive`,
no repair, 1 repeat (a 3-repeat follow-up only if the numbers are interesting).

**Cost and time estimate:** a hunt makes ~7–10 calls. Your full adversarial run cost $0.059, so a hunt
should be ~$0.02–0.05: about **$0.60–1.50 for all 30**. With a hard cap of `--budget 0.25` per hunt, the
worst case is **$7.50**. Time: your real run spent ~8 min in one Gemini stage, so 5–15 min per hunt; with
3 in parallel, roughly 1–3 hours.

**Caveat:** HumanEval is public, so models may have memorised the reference solutions, which inflates
detection. A follow-up set of ~5 hand-written realistic functions with known bugs would check this.

**What I would build first (free, mock-tested):** the corpus builder (mutants plus validity filter), a runner,
and a scorer writing `summary.md` (about 300–400 lines, kept with the benchmark code). You would then run it
yourself with real models after approving the cap.
