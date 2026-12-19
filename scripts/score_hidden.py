"""Score every version in a finished run against a task's hidden tests. No LLM calls ($0).

    python scripts/score_hidden.py runs/<run_id> examples/next_cron_time/hidden/hidden_tests.json [--unsafe-local]

Diagnostic only: the result is written to <run>/hidden_score.json and printed; it never changes the run's state,
winner or regression decisions. Every version is scored, including the ones that were later revised or rejected,
so you can see whether revisions really improved the code and whether the winner was also best on hidden tests.
Code runs in the Docker sandbox unless --unsafe-local is given (only for code you have reviewed).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from ava.execution import ExecLimits, Runner, run_and_judge, select_runner
from ava.models import ExactOracle, ExecStatus, Phase, RaisesOracle, RunState, TestCase, TestInput


def hidden_cases(path: Path) -> list[TestCase]:
    out = []
    for item in json.loads(path.read_text()):
        oracle: Any = (RaisesOracle(exception=item["raises"]) if "raises" in item
                       else ExactOracle(value=item["expect"]))
        out.append(TestCase(author="hidden", phase=Phase.USER, input=TestInput(args=item["args"]), oracle=oracle))
    return out


async def score_versions(runner: Runner, state: RunState, tests: list[TestCase]) -> list[dict[str, Any]]:
    spec = state.spec_versions[0]
    limits = ExecLimits.for_spec(spec)
    rows = []
    for cand in state.candidates:
        results = await run_and_judge(runner, cand, tests, spec, 0, limits)
        failed = [(t, r) for t, r in zip(tests, results, strict=True) if r.status != ExecStatus.PASSED]
        rows.append({"version": cand.id, "agent": cand.agent, "origin": cand.origin,
                     "passed": len(tests) - len(failed), "total": len(tests),
                     "infra_errors": sum(1 for _, r in failed if r.status == ExecStatus.INFRA_ERROR),
                     "failures": [f"{t.input.args!r}: {r.status.value} {r.message[:100]}" for t, r in failed[:8]]})
    return rows


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    run_dir, hidden = Path(argv[0]), Path(argv[1])
    state = RunState.model_validate_json((run_dir / "state.json").read_text())
    tests = hidden_cases(hidden)

    async def go() -> list[dict[str, Any]]:
        return await score_versions(await select_runner("--unsafe-local" in argv), state, tests)

    rows = asyncio.run(go())
    comp = state.mode.get("competition") or {}
    current = set((comp.get("current") or {}).values())
    winner = (comp.get("winner") or {}).get("version")
    for row in rows:
        row["current_at_end"] = row["version"] in current
        row["winner"] = row["version"] == winner
    (run_dir / "hidden_score.json").write_text(json.dumps(rows, indent=1))
    print(f"{'version':<16} {'origin':<8} hidden passed   notes")
    for row in rows:
        notes = ("winner " if row["winner"] else "") + ("current " if row["current_at_end"] else "")
        if row["infra_errors"]:
            notes += f"{row['infra_errors']} infra errors"
        print(f"{row['version']:<16} {row['origin']:<8} {row['passed']:>4}/{row['total']:<4}      {notes}")
    print(f"written to {run_dir / 'hidden_score.json'} (diagnostic only; the run itself is unchanged)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
