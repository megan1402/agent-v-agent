# Contributing

Bug reports, documentation fixes and focused pull requests are welcome. For a larger change, open an issue first. The
competition engine is AVA's core, and new features should support it or the [research question](docs/research/methodology.md).

## Set up

You need macOS or Linux, Python 3.12+ and, for sandbox tests, Docker.

```bash
./scripts/bootstrap.sh
.venv/bin/python -m pytest -q
```

`bootstrap.sh` installs into `.venv`, never your global Python. It reinstalls only when `pyproject.toml` or the script
itself changes. `./ava` runs it automatically, and VS Code can too when you open the folder.

The full test suite takes about five minutes. It uses recorded model answers, so it needs no keys and costs nothing.
Tests that need Docker or the [benchmark dataset](docs/research/methodology.md#run-it) are skipped when those are missing.

Linting uses [ruff](https://docs.astral.sh/ruff/), which is not installed for you: `ruff check src tests scripts`.

## Rules

- Develop with `--mock`. Never add a test that calls a real model.
- Every bug fix needs a regression test. Do not weaken, skip or delete failing tests.
- Record the reason for a new dependency in [DECISIONS.md](DECISIONS.md) before adding it. Significant design choices
  go there too.
- Never commit `.env`, keys or run folders.
- Generated code must never run outside the sandbox without `--unsafe-local`.
- Agents must never see the benchmark's hidden tests. Only `ava.bench.heldout` may read them.
- Do not present mock results as evidence of model quality.
- Update the documentation when you change behaviour, commands or settings.

Start with the [architecture](docs/architecture.md), especially the source map.

## Mock fixtures

Mock answers are JSON files in a task's `mock/` folder, named `<stage>__<agent>.json` or `<stage>.json`. The format is
documented in `src/ava/providers/mock.py`. Mock answers go through the same parsing, validation and budget code as real
ones.

Scripts generate the fixtures, so edit the script rather than its output:

```bash
.venv/bin/python scripts/make_fixtures.py           # parse_duration, merge_intervals, top_k_frequent
.venv/bin/python scripts/make_compete_fixtures.py   # compete_demo
.venv/bin/python scripts/make_hunt_fixtures.py      # bughunt
.venv/bin/python scripts/make_bench_fixtures.py     # bench/mock
```

## Recording a demo

The README has no GIF yet. To make one, start the `ava` server in VS Code, then record Copilot Chat running the mock
`ava_compete` prompt from the README, cut to under 30 seconds. Hide `.env`, other folders and account details. Save it as
`docs/assets/copilot-demo.gif`, link it under "See it work", and say that the answers are recorded.
