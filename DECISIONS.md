# DECISIONS

## Review these
- **`src/` layout** — the spec asks for both a `./ava` wrapper file and an `ava/` package at the repo root; a directory cannot hold both, so the package lives in `src/ava/`.
- **Python 3.13 for the venv** — bootstrap prefers python3.13, then 3.12; the sandbox image is 3.12. Both satisfy 3.12+.

## Log
- P0: setuptools build backend (no extra tool), editable install with `[dev]` extras.
