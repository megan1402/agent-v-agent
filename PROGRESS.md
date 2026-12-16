# PROGRESS

Status legend: **implemented** (code exists) · **tested** (automated tests prove behaviour) ·
**externally verified** (real API / real Docker) · **skipped** (with reason) · **incomplete**.

## Environment facts (2026-12-15)
- Host: macOS (Darwin 25.6), Python 3.13.0 used for `.venv` (3.12 also present).
- Docker CLI 29.8.0 installed; daemon not running at session start. Docker Desktop was launched and came up during P2; from then on Docker tests run for real.
- `ANTHROPIC_API_KEY` not set in the environment; no `.env` present.
- ruff available at /opt/homebrew/bin/ruff (not a project dependency).

## P0 Environment & skeleton
| Feature | Status |
|---|---|
| `scripts/bootstrap.sh` (create venv once, hash-gated pip install) | tested |
| `./ava` wrapper | tested |
| `.vscode/` settings, tasks (bootstrap on folderOpen), launch configs | tested (files/keys) |
| `.env.example`, `.gitignore` | tested |

## P1 Models + execution
| Feature | Status |
|---|---|
| Pydantic models (section 4) | implemented (exercised by P1+ tests) |
| `harness.py` supervisor/child (fresh child per test, READY framing, nonce-framed report) | tested (local) |
| `judge.py` host-side oracles: exact (strict types, float tolerance), raises (subclass via MRO), property no_mutation / max_time_ms, checker, probe | tested |
| Local runner: correct / wrong / unexpected exc / expected subclass exc / infinite loop / memory bomb / deep recursion / network / write outside tmp / secrets+env / os._exit / sys.exit / fake printed JSON / forged result-fd writes / mutation / fork blocked / syntax error | tested |
| Docker runner (`--network none --read-only ...`) | **externally verified** (real Docker Desktop 29.8.0): all 15 classification cases pass in Docker too |
| Fork bomb (Docker only) | **externally verified** (real Docker) |
| Container restrictions without the audit hook (raw script under the same flags: network blocked, read-only rootfs + mounts, uid 10001, no host env leak) | **externally verified** |
| Docker unavailable without `--unsafe-local` → refusal with both options | tested |
| Docker daemon failure / container killed / forged frame → `infra_error`, never a candidate failure; retried once | tested (fake docker binary) |

## P2 Providers + generation
| Feature | Status |
|---|---|
| `ava.toml` + env overrides (`AVA_MODEL`, `AVA_MODEL_<ROLE>`, `AVA_RUNS_DIR`) + `.env` parser | tested |
| Real-run config validation (provider, model, price, key) naming the bad setting; one tiny validation call per model, counted in budget | tested (validation call with a fake failing provider); real call not yet made |
| Mock provider (fixtures per stage/agent; sequences; per-spec-version; per-item rules) | tested |
| Anthropic provider (`output_config.format` json_schema, effort, capability flags; no temperature unless flagged) | tested (parameter building only) — **not externally verified yet** |
| Structured output + one retry with validation error; step marked failed after second failure | tested |
| Budget reservations (cost + tokens), settle with usage-reported cost, per stage/agent | tested |
| Concurrent calls cannot jointly exceed the budget | tested (10 concurrent calls, 3 fit, 7 refused, no overspend) |
| Concurrent GENERATE (solve + blackbox as separate calls); blackbox never sees solutions; attack sees only others' code, anonymized | tested |
| `./ava run examples/parse_duration --mock --unsafe-local --non-interactive` reaches EVALUATE and prints the matrix | tested (CLI subprocess) |
| Same run through the Docker sandbox | externally verified (manual run, 16 s, DONE) |
| Fewer than 2 candidates -> FAILED with message | tested |

## P3 Attack + adjudication + evaluation
| Feature | Status |
|---|---|
| Attack round (others' code, anonymized "Candidate A/B", no results shared) | tested |
| Deterministic layer: malformed, arity, `input_validator`, declared output type, checker-rejected exact values, `max_time_ms` sanity | tested |
| LLM adjudicator: shuffled batches; never sees author/target/results; low confidence -> ambiguous; missing verdict -> ambiguous | tested |
| Exact oracle -> checker conversion when the task has an `output_checker` (several acceptable outputs) | tested (top_k_frequent, incl. investigator's exact answer) |
| Probes: agreement = "unverified agreement" (never mandatory, never in a suite); disagreement -> investigation (outputs anonymized) | tested |
| Cross-check of accepted LLM tests failing every candidate (oracle withheld for exact/raises): agree -> accepted + "possible shared bug"; disagree -> question / unresolved | tested (parse_duration agree, merge_intervals disagree) |
| Trusted-test/spec conflicts -> spec_conflict questions (LLM + deterministic), trusted tests never overridden | tested |
| Dedup with co-discoverers; failure clusters; ranking (trusted > accepted > #passed > clusters > incumbent); version-mismatch refusal; regressions; offense/defense (informational, ties split) | tested |
| report.md (trust levels separate; failed tests / clusters / root causes separate; rejected/disputed/unresolved with reasons; synthesis decisions; regressions; versions; `code --diff`) | tested |
| merge_intervals and top_k_frequent examples with fixtures | tested (both end in DONE with mocks) |

## P4 Clarification + versioning + resume
| Feature | Status |
|---|---|
| ONE consolidated batch of questions (near-duplicates merged), exit code 3, printed + saved | tested (CLI) |
| `ava clarify` (flags or interactive prompt, numbered option or free text) / `ava resume` | tested (CLI) |
| REVISE_SPEC -> spec_v2 (v1 never edited) -> re-adjudicate every non-user test -> new suite version -> REPAIR_CANDIDATES -> EXECUTE | tested |
| Suite versioned whenever accepted tests change (end of every ADJUDICATE), including before the pause | tested (regression test) |
| Hard crash right after ATTACK / EXECUTE / ADJUDICATE / SYNTHESIZE / VERIFY_ATTACK, then resume | tested (failure injection `AVA_TEST_CRASH_AFTER`) |
| SIGKILL at an arbitrary point mid-run, then resume | tested |
| Ctrl-C (SIGINT) -> resumable CANCELLED (exit 130) -> resume | tested |
| Resume from `state.json` alone (no other files) | tested |

## P5 Synthesis + verification loop
| Feature | Status |
|---|---|
| SYNTHESIZE (pick / repair / combine / rewrite, explanation, addressed failures, root-cause claims) | tested |
| VERIFY: replace best only with no regression and rank >= best; rejected regressions recorded | tested (seeded merge_intervals regression rejected) |
| VERIFY-rejected candidates never promoted by later re-ranking | tested |
| VERIFY_ATTACK against the current best -> EXECUTE -> ADJUDICATE (incl. clarification) -> new suite -> re-evaluate ALL candidates | tested |
| Repair loop (REPAIR -> VERIFY -> VERIFY_ATTACK) bounded by `max_repair_iterations` (3) -> DONE_WITH_FAILURES listing every failing test | tested |
| BUDGET_EXHAUSTED when the next stage cannot be reserved; best candidate kept; usage never exceeds the cap | tested |
| Root causes reported only when one fix resolves >= 2 clusters and re-execution confirms | tested |
| Ctrl-C | tested (P4) |
| All 3 examples end-to-end with mocks (CLI) | tested (unsafe-local); parse_duration also externally verified through Docker |
| Full request + response saved per LLM call (`prompts/NNN_stage_agent.json`) | tested |
| **Real-API smoke run of parse_duration in Docker** | **skipped**: no credentials (`ANTHROPIC_API_KEY` unset, no `.env`, no `ant` CLI sign-in). Real API spend during development: **$0.00**. |

## P6 Benchmark
| Feature | Status |
|---|---|
| B1-B4 / C1-C4 as workflow modes of the same orchestrator; B1 exactly one solve call; B2 repairs <= max_repair_iterations | tested |
| C1-C3 token target = C4 measured average; within +-15% checked and reported | tested (mock proof: 0.90-0.96x) |
| Dataset: EvalPlus HumanEval+ Mini v0.1.10 (Apache-2.0), availability + licence checked; MBPP+ downloadable, not wired | externally verified (download) |
| Hidden data only read by `ava.bench.heldout`; import-boundary test (static + runtime); scoring refuses non-final runs | tested |
| Adjudicator precision/recall via reference labels | tested (seeded false positive + true negative) |
| Metrics with bootstrap 95% CIs; SQLite index rebuilt from run folders; summary.md | tested |
| `./ava bench <config> --tasks N` | tested on 3 tasks with mocks (unsafe-local, and all 8 configs x 3 repeats through Docker) |
| Real-API bench (2 tasks) | **skipped**: no credentials. Spend $0.00. |
| Full 30-task benchmark | **not run** (needs real money; command in README) |

## P7 Polish
| Item | Status |
|---|---|
| README (what it is, setup, commands, adding a task, adding a provider, security caveats, VS Code auto-task, benchmark + exact full-run command) | done |
| SECURITY.md (incl. benchmark section) | done |
| DECISIONS.md "Review these" covers P0-P6 | done |
| `ruff check src tests scripts` | clean (ruff 0.x at /opt/homebrew/bin/ruff; not a dependency) |
| Fresh clone: `./ava --help` first run 18 s, second 0.45 s | verified |
| Module size: `execution/harness.py` 446 and `models.py` 410 lines exceed ~400 | known; harness is one stdlib-only file on purpose (it is copied into the sandbox) |

## P8 Non-Anthropic providers (2026-12-16, uncommitted: user commits)
| Criterion | Status | Evidence |
|---|---|---|
| DeepSeek, Gemini, Groq through one OpenAI-compatible provider | done (mock-tested) | tests/test_p8_openai_compat.py, 22 tests |
| Default config needs no Anthropic key | done | test_default_config_needs_no_anthropic_key |
| Per-provider keys from env/.env, https only, missing key named | done | config tests |
| HTTPS works on python.org macOS Python | done | TLS handshake to all three hosts without a key (HTTP 401/404/403) |
| Bench summary names provider:model per role | done | test_p6 needle |
| Real calls with these providers | NOT VERIFIED | first attempt failed on TLS before the fix; $0.00 spent |

## P9 Bug-hunt MVP (2026-12-17, uncommitted: user commits)
Plan and gap analysis: [PLAN.md](PLAN.md). All tests in `tests/test_p9_hunt.py` (mock providers).
| Criterion (brief §24) | Status | Evidence |
|---|---|---|
| Accepts existing Python code (`ava hunt FILE --function NAME`) | done | target-loading tests; CLI test |
| Requirements from docstring + doctest examples (trusted) + `--spec`; code never used as spec | done | `test_target_spec_comes_from_the_docstring_only` |
| Unsupported targets refused with a reason (non-stdlib/relative imports, async, several functions, import-time failure) before any LLM call | done | `test_target_refusals`, `test_a_module_that_cannot_import_fails_before_any_llm_call` |
| Multiple agents generate adversarial tests (black-box from the spec only; attack with the code) | done | `test_no_implementation_is_written_and_the_adjudicator_never_sees_code` |
| Tests validated and executed safely | done | same stack as `ava run`; Docker sandbox test passes for real |
| Reproducible findings distinguished from speculative ones (7 categories, evidence listed, re-run check) | done | `test_findings_are_classified_by_evidence`, `test_flaky_failures_are_unverified_not_bugs` |
| Ambiguities never classified as confirmed bugs; a developer answer can confirm them | done | `test_clarification_turns_an_ambiguity_into_a_developer_confirmed_bug` |
| Repair revalidated against trusted + accepted tests; best validated version kept on regression | done | `test_repair_is_validated_and_the_original_is_untouched`, `test_a_regressing_repair_is_rejected_and_the_target_stays_best` |
| Original file never modified | done | sha/contents checked in tests |
| `findings.json` + runnable `repro_test.py` (fails on the buggy code, passes on a fixed one) | done | `test_findings_json_and_repro_tests` |
| Crash/resume, clarify, show work for hunts | done | `test_hunt_survives_a_hard_crash_and_resumes`, CLI tests |
| Existing `ava run` / bench behaviour unchanged | done | full suite + `test_existing_task_runs_are_unaffected_by_hunt_mode` |
| Derived requirements: premises verbatim + written derivation can confirm; inferred stays potential | done | `test_findings_are_classified_by_evidence`, `test_a_derivation_needs_every_premise_verbatim` |
| Repair accepted only if it fixes a failure (not just no regressions) | done | `test_a_repair_that_fixes_nothing_is_rejected_even_without_regressions` |
| Sandboxed reproduction `ava repro` (current file / `--file` / `--repaired`), read-only | done | CLI test (local runner) + Docker test |
| Requirement sources (docstring + repeatable notes; provenance in findings.json) | done | `test_requirements_come_from_several_labelled_sources` |
| Benchmark adjudicator prompt unchanged by hunt features | done | `test_existing_task_runs_are_unaffected_by_hunt_mode` |
| Architecture review (now vs. deferred) and evaluation proposal | written | PLAN.md sections F-H |
| Real-model hunt | NOT RUN (no paid calls without your approval) | evaluation proposal in PLAN.md H |
| Conflict records, collaborative resolution, hybrid mode, roles-as-lists, presets, MCP, GitHub Action | planned | PLAN.md phases 2-9 |

## Real API spend by Claude during development: $0.00. Real runs since 2026-12-16 were started by the user (e.g. run 20261216-014659, $0.059) and are not counted here.
