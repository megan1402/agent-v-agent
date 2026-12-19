"""Reporting: Rich terminal output and report.md. Never claims correctness; always shows failures."""

from __future__ import annotations

import json
from typing import Optional

from rich.columns import Columns
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from ava import evaluation as E
from ava.agents.prompts import oracle_text
from ava.findings import TARGET_ID, classify, counts, markdown_section
from ava.models import ExecStatus, RunState, RunStateName as S, TestCase, TestStatus, Trust

COLORS = {"passed": "green", "wrong_output": "red", "unexpected_exception": "magenta", "timeout": "yellow",
          "resource_limit": "yellow", "infra_error": "bright_black"}
SHORT = {"passed": "ok", "wrong_output": "WRONG", "unexpected_exception": "EXC", "timeout": "TIME",
         "resource_limit": "LIMIT", "infra_error": "INFRA"}
DISCLAIMER = "Passing the available tests is evidence, not proof of correctness."


def _args(t: TestCase, n: int = 48) -> str:
    s = json.dumps(t.input.args)[1:-1] + (f", {json.dumps(t.input.kwargs)}" if t.input.kwargs else "")
    return s if len(s) <= n else s[: n - 1] + "…"


def current_eval(state: RunState, cid: Optional[str]):
    suite = state.suite
    if suite is None or cid is None:
        return None
    return next((e for e in reversed(state.evaluations) if e.candidate_id == cid and e.suite_version == suite.version),
                None)


def verdict_line(state: RunState) -> str:
    st = state.current_state
    ev = current_eval(state, state.best_candidate_id)
    if st == S.AWAITING_CLARIFICATION:
        return "AWAITING_CLARIFICATION: answer the questions with `ava clarify`, then `ava resume`."
    if ev is None:
        return f"{st.value}: {state.final_message or 'no evaluated candidate'}"
    if state.mode.get("workflow") == "hunt":
        return hunt_verdict(state)
    total = len(ev.passed) + len(ev.failed) + len(ev.missing)
    base = f"best candidate {state.best_candidate_id} passes {len(ev.passed)}/{total} available mandatory tests"
    if st == S.DONE:
        return f"DONE: {base}. {DISCLAIMER}"
    if st == S.DONE_WITH_FAILURES:
        return f"DONE_WITH_FAILURES: {base}; failing: {', '.join(ev.failed + ev.missing)}. {DISCLAIMER}"
    return f"{st.value}: {base}. {state.final_message}".strip()


def hunt_verdict(state: RunState) -> str:
    """One line for a bug hunt: about the developer's code, and the repair if one was accepted."""
    st = state.current_state
    ev = current_eval(state, TARGET_ID)
    if ev is None:
        return f"{st.value}: {state.final_message or 'the target was not evaluated'}"
    c = counts(classify(state))
    total = len(ev.passed) + len(ev.failed) + len(ev.missing)
    found = (f"{c['confirmed_bug']} confirmed bug(s), {c['potential_bug']} potential bug(s), "
             f"{c['performance_concern']} performance concern(s), {c['spec_ambiguity']} ambiguity(ies)")
    line = f"{st.value}: the code passes {len(ev.passed)}/{total} mandatory tests; {found}."
    best = state.best_candidate_id
    if best and best != TARGET_ID:
        bev = current_eval(state, best)
        if bev is not None:
            line += (f" Accepted repair {best} passes {len(bev.passed)}/{total} (see repaired.py; your file was not "
                     "changed).")
    elif state.mode.get("repair") and ev.failed:
        line += " No repair was accepted."
    return f"{line} {DISCLAIMER}"


def candidate_columns(state: RunState) -> list[str]:
    return [c.id for c in state.candidates]


def matrix_table(state: RunState) -> Table:
    idx = E.index_results(state.results)
    cids = candidate_columns(state)
    suite_ids = set(state.suite.test_ids) if state.suite else set()
    tbl = Table(title=f"Evaluation matrix (spec v{state.spec.version}, suite v{state.suite.version if state.suite else '-'})",
                show_lines=False)
    for col in ("test", "trust", "status", "oracle", "input"):
        tbl.add_column(col, overflow="fold", max_width=34 if col == "input" else None)
    for c in cids:
        tbl.add_column(c + (" *" if c == state.best_candidate_id else ""), justify="center")
    rows = [t for t in state.all_tests() if t.id in suite_ids] + [t for t in state.tests if t.is_probe and
                                                                  t.status == TestStatus.ACCEPTED]
    for t in rows:
        cells = []
        for c in cids:
            r = idx.get((c, t.id))
            if r is None:
                cells.append("·")
            elif t.is_probe:
                cells.append(f"[cyan]{(r.raw_output_repr or r.exception_type or r.status.value)[:10]}[/]")
            else:
                cells.append(f"[{COLORS[r.status.value]}]{SHORT[r.status.value]}[/]")
        status = "probe" if t.is_probe else t.status.value
        tbl.add_row(t.id[:9], t.trust.value, status, oracle_text(t.oracle)[:28], _args(t), *cells)
    return tbl


def failure_sections(state: RunState) -> tuple[list[str], list[str], list[str]]:
    """(failed tests, failure clusters, confirmed root causes) for the best candidate, reported separately."""
    ev = current_eval(state, state.best_candidate_id)
    failed = [f"{tid} ({state.test(tid).status.value if tid not in {t.id for t in state.spec.trusted_tests} else 'trusted'})"
              for tid in (ev.failed if ev else [])] if ev else []
    clusters = list(ev.clusters) if ev else []
    roots = [f"{rc.description} (fix: {rc.fix}; clusters resolved: {len(rc.cluster_keys)})"
             for c in state.candidates for rc in c.root_causes if rc.confirmed]
    return failed, clusters, roots


def cost_lines(state: RunState) -> list[str]:
    b = state.budget
    lines = [f"cost: estimated/reserved ${b.total_reserved_usd:.4f} | usage-reported ${b.usage_reported_usd:.4f} "
             f"(model cost: token counts x price table) | estimated bill ${b.billed_usd:.4f} (free-tier calls $0; "
             f"the real bill may differ) | budget ${b.max_cost_usd:.2f}",
             f"tokens: in {b.tokens_in} / out {b.tokens_out}"]
    for title, table in (("per stage", b.per_stage), ("per agent", b.per_agent)):
        parts = [f"{k}: ${v.usage_reported_usd:.4f} (billed ${v.billed_usd:.4f}, reserved ${v.reserved_usd:.4f}), "
                 f"{v.tokens_in}+{v.tokens_out} tok, "
                 f"{v.calls} calls, {v.latency_ms / 1000:.1f}s" for k, v in sorted(table.items())]
        lines.append(f"{title}: " + ("; ".join(parts) if parts else "none"))
    return lines


def print_summary(state: RunState, console: Console, show_code: bool = True) -> None:
    """Terminal report."""
    console.rule(f"[bold]{state.run_id}[/] — {state.current_state.value}")
    if state.candidates:
        console.print(matrix_table(state))
    by_trust = {tr: [t for t in state.all_tests() if t.trust == tr] for tr in Trust}
    for tr, ts in by_trust.items():
        console.print(f"[bold]{tr.value}[/] tests: {E.status_counts(ts) or '{}'}")
    hunt = state.mode.get("workflow") == "hunt"
    if not hunt:  # in a bug hunt, findings (printed by the CLI) replace the candidate comparisons
        failed, clusters, roots = failure_sections(state)
        console.print(f"[bold]Failed tests (best):[/] {', '.join(failed) or 'none'}")
        console.print(f"[bold]Failure clusters (heuristic, not 'unique bugs'):[/] {len(clusters)}")
        for c in clusters:
            console.print(f"  - {c}")
        console.print(f"[bold]Root causes (confirmed by re-execution):[/] {'; '.join(roots) or 'none confirmed'}")
        scores = E.offense_defense(state.tests, state.candidates, E.index_results(state.results), state.suite)
        if scores:
            console.print("[bold]Offense/Defense (informational only, never decides correctness):[/] "
                          + ", ".join(f"{a}: off {s['offense']} def {s['defense']}" for a, s in scores.items()))
    for q in state.clarifications:
        console.print(f"[bold]Clarification {q.id}[/] ({q.kind}): {q.question} -> "
                      f"{q.answer or '[yellow]unanswered[/]'}")
    if show_code and state.candidates:
        firsts = [c for c in state.candidates if c.round == 0 and c.origin in ("solve", "target")][:3]
        best = [state.candidate(state.best_candidate_id)] if state.best_candidate_id else []
        panels = [Panel(Syntax(c.code, "python", line_numbers=False, word_wrap=True),
                        title=c.id + (" (final)" if c in best else ""))
                  for c in firsts + [b for b in best if b not in firsts]]
        console.print(Columns(panels, equal=True, expand=True))
    for line in cost_lines(state):
        console.print(line)
    color = {"DONE": "green", "DONE_WITH_FAILURES": "red"}.get(state.current_state.value, "yellow")
    console.print(f"[bold {color}]{verdict_line(state)}[/]")


def markdown(state: RunState) -> str:
    """report.md contents."""
    idx = E.index_results(state.results)
    cids = candidate_columns(state)
    out = [f"# Run {state.run_id}", "", f"- task: `{state.task_id}`  state: **{state.current_state.value}**",
           f"- mode: `{json.dumps({k: v for k, v in state.mode.items() if k in ('workflow', 'mock', 'unsafe_local', 'non_interactive', 'runner', 'repair')})}`",
           f"- spec versions: {[s.version for s in state.spec_versions]}; suite versions: "
           f"{[(s.version, s.spec_version, len(s.test_ids)) for s in state.suite_versions]} (version, spec, #tests)",
           "", f"**Verdict:** {verdict_line(state)}", ""]
    if state.mode.get("workflow") == "hunt":
        out += markdown_section(state, classify(state))
    if state.mode.get("workflow") == "compete":
        from ava.compete import history_markdown  # local: compete imports the stage chain
        out += history_markdown(state) + [""]
    out += ["## Evaluation matrix", ""]
    suite_ids = state.suite.test_ids if state.suite else []
    out.append("| test | trust | status | oracle | input | " + " | ".join(cids) + " |")
    out.append("|" + "---|" * (5 + len(cids)))
    for tid in suite_ids:
        t = state.test(tid) if tid not in {x.id for x in state.spec.trusted_tests} else \
            next(x for x in state.spec.trusted_tests if x.id == tid)
        cells = [(SHORT[r.status.value] if (r := idx.get((c, tid))) else "·") for c in cids]
        out.append(f"| {tid} | {t.trust.value} | {t.status.value} | {oracle_text(t.oracle)} | `{_args(t, 60)}` | "
                   + " | ".join(cells) + " |")
    out += ["", f"Comparisons use spec v{state.suite.spec_version if state.suite else '-'} / "
                f"suite v{state.suite.version if state.suite else '-'}; candidates are only compared on the same versions.",
            "", "## Tests by trust level", ""]
    for tr in Trust:
        ts = [t for t in state.all_tests() if t.trust == tr]
        out.append(f"- **{tr.value}**: {len(ts)} — {E.status_counts(ts)}")
    failed, clusters, roots = failure_sections(state)
    out += ["", "## Failed tests (best candidate)", ""] + [f"- {f}" for f in failed or ["none"]]
    out += ["", "## Failure clusters (heuristic; not a count of unique bugs)", ""] + [f"- `{c}`" for c in clusters or ["none"]]
    out += ["", "## Root causes (only those confirmed by re-execution)", ""] + [f"- {r}" for r in roots or ["none confirmed"]]
    out += ["", "## Rejected / disputed / unresolved / ambiguous tests", ""]
    for t in state.tests:
        if t.status in (TestStatus.REJECTED, TestStatus.DISPUTED, TestStatus.UNRESOLVED, TestStatus.AMBIGUOUS) \
                or t.flags or t.probe_outcome:
            why = t.adjudication.reasoning if t.adjudication else ""
            out.append(f"- `{t.id}` [{t.status.value}, {t.trust.value}, by {t.author}"
                       f"{', co: ' + ','.join(t.co_discoverers) if t.co_discoverers else ''}] input `{_args(t, 60)}` "
                       f"{oracle_text(t.oracle)} — {why[:200]} {('; flags: ' + '; '.join(t.flags)) if t.flags else ''}"
                       f"{('; probe: ' + t.probe_outcome) if t.probe_outcome else ''}")
    out += ["", "## Clarifications", ""] + _or_none([
        f"- {q.id} ({q.kind}) {q.question} options={q.options} -> **{q.answer or 'unanswered'}** "
        f"(spec v{q.spec_version_from}->{q.spec_version_to or '-'})" for q in state.clarifications])
    out += ["", "## Synthesis decisions", ""] + _or_none([f"- {json.dumps(d)}" for d in state.synthesis_decisions])
    out += ["", "## Rejected regressions", ""] + _or_none([
        f"- {r.candidate_id} vs best {r.against_best} (spec v{r.spec_version}, suite v{r.suite_version}): "
        f"{r.reason}; regressed: {r.regressed_tests}" for r in state.rejected_regressions])
    scores = {} if state.mode.get("workflow") == "hunt" else E.offense_defense(state.tests, state.candidates, idx,
                                                                                state.suite)
    out += ["", "## Offense / Defense (informational only)", ""] + [f"- {a}: offense {s['offense']}, defense {s['defense']}"
                                                                     for a, s in scores.items()]
    out += ["", "## Candidates", ""]
    for c in state.candidates:
        ev = current_eval(state, c.id)
        out.append(f"- `{c.id}` ({c.origin}, agent {c.agent}, round {c.round}, spec v{c.spec_version}, parents "
                   f"{c.parent_ids}): passes {len(ev.passed) if ev else '?'} / clusters {len(ev.clusters) if ev else '?'}")
    if len(state.candidates) >= 2:
        a, b = state.candidates[0].id, state.best_candidate_id or state.candidates[-1].id
        out += ["", f"Compare any two: `code --diff candidates/{a}.py candidates/{b}.py`"]
    out += ["", "## Cost", ""] + [f"- {line}" for line in cost_lines(state)]
    if state.failed_steps:
        out += ["", "## Failed agent steps", ""] + [f"- {s}" for s in state.failed_steps]
    out += ["", "## Events", ""] + [f"- {e.ts} [{e.state}] {e.message}" for e in state.events[-200:]]
    out += ["", f"_{DISCLAIMER}_", ""]
    return "\n".join(out)


def _or_none(items: list[str]) -> list[str]:
    return items or ["- none"]


def status_color(status: ExecStatus) -> str:
    return COLORS[status.value]
