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
