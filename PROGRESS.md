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
