#!/usr/bin/env bash
# Idempotent environment bootstrap. Creates .venv (if missing) and installs
# dependencies only when pyproject.toml changed since the last install.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv"
HASH_FILE="$VENV/.deps-hash"
QUIET="${AVA_BOOTSTRAP_QUIET:-0}"

log() { if [ "$QUIET" != "1" ]; then echo "[bootstrap] $*" >&2; fi; }

find_python() {
  for cand in python3.13 python3.12 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        command -v "$cand"; return 0
      fi
    fi
  done
  return 1
}

if [ ! -x "$VENV/bin/python" ]; then
  PY="$(find_python)" || { echo "[bootstrap] Python 3.12+ not found" >&2; exit 1; }
  log "creating virtualenv with $PY"
  "$PY" -m venv "$VENV"
fi

NEW_HASH="$(shasum -a 256 "$ROOT/pyproject.toml" | awk '{print $1}')"
OLD_HASH=""
if [ -f "$HASH_FILE" ]; then OLD_HASH="$(cat "$HASH_FILE")"; fi

if [ "$NEW_HASH" != "$OLD_HASH" ]; then
  log "installing dependencies (pyproject.toml changed or first run)"
  if [ "$QUIET" = "1" ]; then
    "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -e "$ROOT[dev]" >&2
  else
    "$VENV/bin/python" -m pip install --disable-pip-version-check -e "$ROOT[dev]" >&2
  fi
  echo "$NEW_HASH" > "$HASH_FILE"
else
  log "dependencies up to date"
fi
