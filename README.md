# agent-v-agent (`ava`)

Adversarial multi-agent code generation for small, well-specified Python functions, and bug hunting in
existing ones (`ava hunt`, below).

Several LLM agents (builder, skeptic, optionally optimizer) independently write a solution and black-box
tests from a task specification. Then they attack each other's code with targeted tests. Every generated
test is adjudicated in layers: deterministic checks, an LLM adjudicator that never sees who wrote the test
or how candidates did on it, probe investigation, and a cross-check for tests every candidate fails. If
the spec doesn't settle a question, ava asks you **one batch** of questions. The tests that survive are
executed against every candidate in a sandbox. Next a synthesizer combines or repairs the best
candidates, and a verification loop (attack the current best, re-adjudicate, re-evaluate everything,
repair ≤ 3 times) keeps or rejects each change. A change that regresses is never accepted.

The result is **evidence, not proof**: the report says "passes N/M available mandatory tests" and lists
every failing, disputed, unresolved and rejected test with its reason. It never says "correct".

Status per feature: [PROGRESS.md](PROGRESS.md). Design decisions to review: [DECISIONS.md](DECISIONS.md).
Threat model: [SECURITY.md](SECURITY.md).

## Setup

Requirements: macOS or Linux, Python 3.12+ (3.13 preferred), Docker (Docker Desktop on macOS) for
sandboxed execution.

```bash
./ava --help          # first run creates .venv and installs dependencies (~20 s); later runs do no pip work
```

`scripts/bootstrap.sh` creates `.venv` and reinstalls only when `pyproject.toml` changes. Nothing is ever
installed into the global Python. **VS Code:** opening the folder runs the bootstrap automatically
(`.vscode/tasks.json`, `runOn: folderOpen`). VS Code asks once to allow automatic tasks. Launch configs
for the three examples and pytest are in `.vscode/launch.json`.

Real API runs need keys for the providers your roles use. Put them in the environment or in the
git-ignored `.env`:

```bash
DEEPSEEK_API_KEY=...     # builder, synthesizer (default ava.toml)
GEMINI_API_KEY=...       # skeptic
GROQ_API_KEY=...         # adjudicator (and the optional optimizer)
# ANTHROPIC_API_KEY=...  # only if a role uses provider = "anthropic"
```

Providers, models and prices live in `ava.toml`. The defaults put each role on a different provider
(DeepSeek builds, Gemini attacks, Groq judges), so no Anthropic key is needed. **Check the model IDs and
the prices before a real run** (the Groq prices are from third-party trackers). The budget cap
(`max_cost_usd`, default $2 per run) is enforced by reserving each call's worst case first. Override
models with `AVA_MODEL` (all roles) or `AVA_MODEL_<ROLE>` (e.g. `AVA_MODEL_SKEPTIC`); a model
override keeps the role's provider.

## Commands

```bash
./ava compete examples/compete_demo --mock --unsafe-local --agents builder,skeptic,optimizer  # free demo
./ava compete <task> --rounds 3 --regression-policy reject --same-model deepseek:deepseek-flash
./ava history <run-id> [--code]                        # a competition round by round, with diffs
./ava build "parse durations like 1h30m into seconds" -o durations.py   # build from a plain request
./ava build --from request.md -o src/durations.py      # request in a file; >>> examples become trusted tests
./ava run examples/parse_duration                      # real API, Docker sandbox, may pause with questions
./ava run examples/parse_duration --mock --unsafe-local --non-interactive   # offline demo, no sandbox
./ava run <task> --agents builder,skeptic,optimizer --budget 1.50
./ava hunt <file.py> --function <name> [--repair]       # review existing code (see Bug hunt)
./ava clarify <run-id>                                 # answer the batch (prompted), or:
./ava clarify <run-id> --answer q1=1 --answer q2="free text"
./ava resume <run-id>                                  # continue after questions, Ctrl-C or a crash
./ava show <run-id> [--no-code]                      # summary; report.md has `code --diff` lines
./ava list
./ava bench <config> --tasks 30                        # research benchmark, see below
```

Exit codes: 0 DONE, 1 DONE_WITH_FAILURES, 2 FAILED/refused, 3 AWAITING_CLARIFICATION, 4 BUDGET_EXHAUSTED,
130 CANCELLED.

Each run writes `runs/<YYYYmmdd-HHMMSS>_<task>/`. It holds `state.json` (enough to resume),
`spec_vN.json`, `suite_vN.json`, `candidates/*.py`, `prompts/NNN_<stage>_<agent>.json` (full request and
response of every LLM call), `results.jsonl`, captured stdout/stderr and `report.md`.

`--non-interactive` never pauses. Ambiguous tests are excluded and reported as unresolved.

## Competition (ava compete)

`./ava compete <task>` is the iterative adversarial competition (PLAN.md §3). Each agent writes its own
implementation and black-box tests; then, every round, each agent attacks the others' **current** versions,
the attacks are validated (input validator, blinded adjudicator, cross-checks) and executed in the sandbox,
and each agent revises **its own** code from the verified failures against it. The next round attacks the
revised versions. All versions are kept; every accepted test stays in the suite.

- `--rounds N` attack rounds (default 3), `--patience N`, `--regression-policy reject|accept` (may a revision
  break a test its previous version passed?), `--budget` (split equally between competitors, with a share for
  adjudication), `--same-model provider:model` for a homogeneous competition (otherwise each agent uses its
  configured model). Defaults live in `[competition]` in `ava.toml`.
- Every competitor gets the same neutral prompt and the same `max_tokens`; when revising it sees only its own
  code and the verified failures (input, expected, observed, requirement), never who found them.
- The winner is ranked on execution results only (trusted tests, accepted tests passed, failure clusters,
  regressions, then a seeded tie-break). "Converged" means no verified failure remains: evidence, not proof.
- `./ava history <run-id> [--code]` shows each round: attacks (new / already known / rejected and why),
  verified failures with observed output, revisions (adopted or rejected and why, with diffs), usage
  (calls, tokens, cost, test runs, time) and the winner's ranking table. It is also in `report.md`.
- Ambiguous tests are excluded (competitions never pause for questions yet).

The free demo (`examples/compete_demo`, mock models) plays a full scenario: three different buggy
implementations, a genuine bug found in each, a revision rejected for breaking passing tests, revisions that
introduce new bugs which later attacks find, and a winner chosen on verified results.

## Build from a plain request

`./ava build "..."` (or `--from request.md`) builds one function from what you write, with no task file:

1. One agent drafts the **interface**: function name, signature with types, and input/output notes. It
   is printed and labelled in the spec as AVA's choice. Your request stays the actual specification,
   word for word, and `>>>` examples in it become trusted tests. Use `--function name` to fix the name,
   or `--signature 'def f(s: str) -> int'` to skip the draft.
2. Then the normal adversarial pipeline runs: competing solutions, black-box tests, attacks, adjudication
   against your request, sandboxed execution, repair and synthesis. Points your request leaves open
   become **questions for you** (answer, then `./ava resume <run-id>`), or with `--non-interactive` they
   are excluded.
3. The best code is always saved as `solution.py` in the run folder. `-o path.py` also writes it into
   your project, but **only if it passed every mandatory test**, and never over an existing file unless you
   pass `--force`.

Inputs that do not match the drafted parameter types (e.g. `None` for `s: str`) are outside the spec, so no
test can demand particular behaviour for them. Builds are limited to one standard-library function for now;
classes, several functions and editing existing files are planned (PLAN.md G1 and I).

Offline demo: `./ava build --from examples/plain_request/request.md --mock --mock-dir examples/parse_duration/mock -o /tmp/d.py`

## Bug hunt: review existing code

```bash
./ava hunt path/to/module.py --function my_func      # agents try to prove bugs in YOUR function
./ava hunt path/to/module.py -f my_func --spec notes.md --repair  # --spec is repeatable
./ava repro <run-id>                                 # after fixing: re-check every finding in the sandbox
./ava hunt examples/bughunt/durations.py --mock --non-interactive --repair   # free offline demo
```

Nobody writes an implementation. Your function is the only candidate, and every agent tries to
prove it wrong:

1. **Requirements** come only from what you wrote down: the docstring, its `>>>` examples (these become
   trusted tests) and an optional `--spec` notes file. The code is never treated as its own
   specification. With no docstring, almost every claim can only become a question for you.
2. **Black-box tests** are written from those requirements alone, without seeing the code. **Attack
   tests** are written by agents that read your whole module.
3. Every test is validated by the same layers as in `ava run`: deterministic checks, then a blinded
   adjudicator, then an **independent cross-check** of every accepted test your code fails. It runs in
   the Docker sandbox, and each failure is **re-run** on a fresh sandbox to catch flaky results.
4. Each claim becomes a **finding**:

| Category | Meaning |
|---|---|
| confirmed bug | Fails a docstring example, or a requirement you confirmed when asked, or: the adjudicator accepted it with high confidence, an independent cross-check agreed, the requirement is written in your docs (quoted verbatim, or derived step by step from clauses quoted verbatim), and the failure reproduced |
| potential bug | Fails an accepted test, but one of those conditions is missing, e.g. the requirement is only inferred (the finding says which) |
| performance concern | Timeout or resource limit on a valid input |
| specification ambiguity | Your code's behaviour only counts as wrong under a requirement you never wrote down. `ava` asks you (or with `--non-interactive`, reports it) |
| unverified | The failure did not reproduce consistently |
| invalid | A claimed bug that did not hold up (the test was rejected), with the reason |
| security concern | Reserved: not detected yet |

The run folder gets `findings.json` (machine-readable, format `ava-findings/1`) and a findings section in
`report.md`. After you change your code, `./ava repro <run-id>` re-runs every finding's test **in the
sandbox** against the file as it is now and says which are fixed (`--file other.py` or `--repaired` to check
something else). `repro_test.py` contains the same checks as a plain test file, but it runs your code on
your own machine. With `--repair`, the synthesizer proposes a fix. It is accepted only if it **fixes at
least one failure** and breaks nothing your code passes, and it is written to `repaired.py` + `repair.diff`. **Your file is never modified.** Exit codes: 0 no failing mandatory
test, 1 bugs found, 3 waiting for your answers (`ava clarify` / `ava resume` work as for `ava run`).

Current limits: one top-level function at a time, in a self-contained module that imports only the
standard library; arguments must be JSON-encodable (no objects, files or classes). The function's
source and docstring are sent to the providers of the roles you use.

## Execution and security

Generated code runs in a Docker container by default: no network, read-only root filesystem,
`--cap-drop ALL`, no-new-privileges, non-root user, pids/memory/CPU limits, no environment variables
(never the API key), and a fresh Python process per test. If Docker isn't available, ava **refuses** and
explains the two options. It never falls back silently.

`--unsafe-local` runs generated code **directly on your machine**. It is **not a sandbox**. Use it only
with mock fixtures or code you have read. Even Docker isn't a strong boundary against a determined
attacker: use gVisor, Firecracker or a throwaway VM for untrusted tasks. Details in
[SECURITY.md](SECURITY.md).

## Adding a task

Create `examples/<name>/task.toml` (see `examples/parse_duration/task.toml`):

```toml
task_id = "my_task"
title = "..."
function_name = "f"
signature = "def f(xs: list[int]) -> int"      # must start with "def <function_name>("
description = """What f does, precisely."""
input_requirements = "..."
output_requirements = "..."
constraints = ["Use only the Python standard library."]
# optional trusted code (runs on the host, never generated):
input_validator = '''
def validator(input):            # input = {"args": [...], "kwargs": {...}} -> bool
    return True
'''
output_checker = '''
def checker(input, output):      # use when several outputs are acceptable -> bool
    return True
'''
# optional: float_tolerance = 1e-9, [performance] max_ms_per_call = 1000

[[trusted_tests]]                 # 3-6 recommended; each needs expect / raises / checker / property
args = [[1, 2]]
expect = 3
```

Trusted tests are never overridden by agents. If one conflicts with the description, ava asks you.
For offline development, add mock fixtures in `examples/<name>/mock/` (format documented in
`src/ava/providers/mock.py`; generators in `scripts/make_fixtures.py`).

## Adding a provider

**OpenAI-compatible APIs** (most hosted models) need only config. Add a table to `ava.toml`, its prices,
and the key to `.env`:

```toml
[providers.myhost]
base_url = "https://api.myhost.example/v1"   # https only; requests go to <base_url>/chat/completions
key_env = "MYHOST_API_KEY"
capabilities = { structured_output = "json_object" }   # or "json_schema" / "prompt"

[agents.skeptic]
provider = "myhost"
model = "some-model"

[prices."some-model"]
input_per_mtok = 1.0
output_per_mtok = 2.0
```

Use `structured_output = "json_schema"` only for models documented to support strict schemas;
`supports_effort = true` sends `reasoning_effort` from the role's `inference.effort`.

**Other APIs:** implement the `Provider` protocol in `src/ava/providers/base.py`:

- `name`
- `capabilities(model, overrides) -> Capabilities` (json_schema, effort, temperature...)
- `async complete(LLMRequest) -> LLMResponse`, which must return usage-reported tokens and raise
  `ProviderError(billed_unknown=...)` on failure.

Then add it to `build_providers` in `src/ava/providers/__init__.py` and to `BUILTIN_PROVIDERS` in
`src/ava/config.py`, and add its prices to `ava.toml`. Agents only produce structured data through
`ava.llm.LLM`, which handles reservations, schema validation and the single retry. A provider never
sees run state.

## Benchmark

Compares, on held-out tests the agents never see:

- B1: single agent, one attempt
- B2: self-tests + self-repair
- B3: several agents + selection
- B4: full pipeline
- C1–C3: the same ideas at a token budget equal to C4's measured average, within ±15%

The dataset is EvalPlus HumanEval+ Mini v0.1.10 (Apache-2.0). Download it once (it's git-ignored):

```bash
mkdir -p bench/data && curl -L -o bench/data/HumanEvalPlus-Mini-v0.1.10.jsonl.gz \
  https://github.com/evalplus/humanevalplus_release/releases/download/v0.1.10/HumanEvalPlus-Mini.jsonl.gz
```

Proof run with mocks (3 tasks have fixtures in `bench/mock/`):

```bash
./ava bench all --tasks 3 --mock                 # Docker; add --unsafe-local to skip the sandbox
```

**Full run (real money; it has NOT been run during development):**

```bash
./ava bench all --tasks 30 --repeats 3 --confirm-spend
./ava bench B1,C2 --tasks 5 --repeats 1 --budget 0.25 --max-total 0.75 --confirm-spend   # small, hard $0.75 limit
```

`--budget` caps each run; `--max-total` is a hard limit for the whole benchmark: a run starts only if its
cap still fits in what is left, so the total cannot exceed it (in price-table terms). If the limit is
reached, the remaining runs are skipped and `summary.md` says so. A per-run cap smaller than the most a
single call can cost is refused, because such runs could not do anything.

That's 8 configurations × 3 repeats × 30 tasks = 720 runs, each capped at `max_cost_usd`; the command
prints the worst case and refuses without `--confirm-spend`. Output: `bench/results/<timestamp>/` with
run folders, `index.sqlite` (rebuilt from the run folders) and `summary.md`. Only `ava.bench.heldout` reads
the dataset; a test checks that agents, providers, adjudication, synthesis and the orchestrator never
import it.

## Development

```bash
.venv/bin/python -m pytest -q          # all tests use mock providers; Docker tests skip if Docker is absent
.venv/bin/python scripts/make_fixtures.py && .venv/bin/python scripts/make_bench_fixtures.py
.venv/bin/python scripts/make_hunt_fixtures.py   # examples/bughunt/mock
ruff check src tests scripts           # if ruff is installed (not a dependency)
```
