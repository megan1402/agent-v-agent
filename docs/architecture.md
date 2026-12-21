# Architecture

How AVA works inside. For what each workflow does for you, start with the pages in [features](features/compete.md).

## Two code workflows

AVA has two separate ways to produce code. Many details differ, so check which one a page is describing.

| | Competition | Synthesis pipeline |
|---|---|---|
| Used by | `ava compete`, `ava_compete` | `ava run`, `ava build`, benchmark B4 and C4 |
| Attack rounds | Repeated (default 3) | One, then attacks on the best candidate |
| Who changes the code | Each agent revises its own | A synthesizer model picks, repairs, combines or rewrites |
| Result | The best competitor's version, unchanged | The best verified candidate, often a merged one |
| A change that regresses | Rejected by default; `--regression-policy accept` adopts it | Never replaces the best |
| Unclear specification | Ambiguous tests are excluded | Pauses with questions, unless `--non-interactive` |
| Agent instructions | Identical for everyone | Role-specific (builder, skeptic, optimizer) |

`ava hunt` reuses the validation and repair parts on your existing code. `ava ask` shares the model and budget layers
but runs no code and has its own small driver.

## Competition

```mermaid
stateDiagram-v2
    [*] --> INTAKE
    INTAKE --> GENERATE
    GENERATE --> ATTACK
    ATTACK --> EXECUTE
    EXECUTE --> ADJUDICATE
    ADJUDICATE --> EVALUATE
    EVALUATE --> REPAIR_CANDIDATES: after an attack round
    REPAIR_CANDIDATES --> EXECUTE
    EVALUATE --> ATTACK: after a revision
    EVALUATE --> [*]: stop rule met
```

`EVALUATE` runs twice per round. After an attack it scores the current versions and checks the stop rules. After a
revision it makes the regression decision. Tests run *before* the LLM adjudicates them, but the adjudicator never sees
the results. Only current versions and pending revisions are executed. Older versions keep their recorded results.

Rules for ranking, regressions, fairness and stopping are in [Compete](features/compete.md).

## Synthesis pipeline

```mermaid
flowchart TD
    A[Solutions and black-box tests] --> B[One attack round]
    B --> C[Execute and validate]
    C --> D[Synthesize a candidate]
    D --> E[Verify it against the best so far]
    E --> F[Attack the best candidate]
    F --> G[Execute and validate]
    G --> H{Any failures?}
    H -- No --> I[Done]
    H -- "Yes, up to 3 repairs" --> J[Repair]
    J --> E
```

A new candidate replaces the best only if it ranks at least as high and breaks nothing the best passes. If the
specification leaves something open, the run asks one batch of questions, updates the specification with your answers
and judges the generated tests again.

## Test validation

| Layer | Detail |
|---|---|
| Trusted tests | Requirements from the task author. A possible conflict with the description is flagged, not silently resolved |
| Deterministic | Malformed tests, arguments that do not fit the signature, the task's `input_validator`, the declared return type, impossible time limits. Runs before execution |
| LLM adjudication | Shuffled batches (12 tests by default). Sees the specification, input, expected result and rationale. Low confidence counts as ambiguous |
| Probes | Tests with no expected value. Agreement between implementations is recorded as "unverified agreement", never as proof. Disagreement is investigated against the specification |
| Cross-check | For accepted tests that every candidate fails. For exact and exception tests, the second judge does not see the expected value; AVA compares the two |

A test ends up accepted, rejected, ambiguous or unresolved. "No verdict" (a failed call) is recorded separately from
"ambiguous". Duplicate tests are merged, and later finders are recorded as co-discoverers. Validation is never a vote
between candidates.

Benchmark baselines (B1–B3 and C1–C3) use only the deterministic layer.

## Execution

- Docker is the default runner: one locked-down container per candidate and batch, and a fresh Python process per test.
- The sandbox reports raw results. The host decides pass or fail in `execution/judge.py`, which never imports candidate
  code.
- Comparison is strict (`True` is not `1`, `3` is not `3.0`) unless the task sets `float_tolerance`.

[SECURITY.md](../SECURITY.md) covers the threat model and the result trust boundary.

## Budgets

Before each model call, AVA reserves the most that call could cost. Afterwards it settles at the reported token counts.
A call that does not fit the remaining budget is never sent. Competitors also have their own equal caps.

The meaning of each cost figure is in [configuration](configuration.md#budgets-and-cost-figures).

## Run folder

Each run writes `runs/<YYYYmmdd-HHMMSS>_<task>/`, which is git-ignored:

| File | Contents |
|---|---|
| `state.json` | The whole run. The source of truth, and enough to resume |
| `report.md` | The readable report. `history.md` is added by `ava history` |
| `spec_vN.json`, `suite_vN.json` | Each version of the specification and the accepted test suite |
| `candidates/*.py` | Every version of the code |
| `prompts/NNN_<stage>_<agent>.json` | The full request and response of every model call |
| `results.jsonl` | Append-only log of test results |

Builds add `solution.py`. [Hunts](features/hunt.md#output) and [ask runs](features/ask.md#output-and-limits) write their
own files. State is saved after every step, so an interrupted run resumes from the last completed one.

## Source map

| Path (`src/ava/`) | Purpose |
|---|---|
| `cli.py`, `mcp_server.py`, `jobs.py` | Command line, MCP server and its background jobs |
| `orchestrator.py` | State machine: the only module that moves a run between states |
| `stages.py`, `stages_loop.py` | Shared steps and the synthesis pipeline |
| `compete.py`, `hunt.py`, `build.py`, `ask.py`, `workflows.py` | The workflows (`workflows.py` holds the benchmark baselines) |
| `adjudication.py`, `evaluation.py`, `synthesis.py` | Test validation, ranking, merging and repair |
| `llm.py`, `budget.py`, `providers/` | Model calls, spending limits, provider adapters |
| `execution/` | Docker and local runners, sandbox harness, host-side judge |
| `bench/` | Benchmark. Only `bench/heldout/` reads the hidden tests |

Model replies are structured JSON, checked against a schema, with at most one retry after an unusable reply. The reasons
behind the design are in [DECISIONS.md](../DECISIONS.md).
