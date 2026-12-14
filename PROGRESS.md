# PROGRESS

Status legend: **implemented** (code exists) · **tested** (automated tests prove behaviour) ·
**externally verified** (real API / real Docker) · **skipped** (with reason) · **incomplete**.

## Environment facts (2026-12-15)
- Host: macOS (Darwin 25.6), Python 3.13.0 used for `.venv` (3.12 also present).
- Docker CLI 29.8.0 installed; daemon **not running** at session start.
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
| Docker runner (`--network none --read-only ...`) | implemented; same cases parametrized for Docker — **skipped: Docker daemon not running** (Docker Desktop was launched but did not come up during P1) |
| Fork bomb (Docker only) | implemented test — **skipped: no Docker daemon** |
| Docker unavailable without `--unsafe-local` → refusal with both options | tested |
| Docker daemon failure / container killed / forged frame → `infra_error`, never a candidate failure; retried once | tested (fake docker binary) |
