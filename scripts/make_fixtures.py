"""Generate the mock fixtures for the shipped examples.

Seeded scenarios (section 9):
* parse_duration: seeded AMBIGUITY (empty string / whitespace / uppercase), seeded INVALID tests
  (validator-rejected input, wrong output type, malformed JSON, wrong arithmetic), seeded SHARED BUG
  (components out of order accepted by both candidates), probe agreement and probe disagreement.
* merge_intervals: seeded SYNTHESIZED REGRESSION (synth output mutates its input and is rejected),
  verification attack + repair loop, a disputed test whose cross-check disagrees (-> question).
* top_k_frequent: SEVERAL ACCEPTABLE OUTPUTS (ties) handled by the trusted output_checker.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixtures_lib import NO_CONFLICTS, T, cross, investigation, rules, solve, tests, verdict, write  # noqa: E402

ROOT = Path(__file__).resolve().parents[1] / "examples"


def parse_duration() -> None:
    order = "Components appear in the order h, m, s, and each unit appears at most once."
    fmt = "Strings that do not follow this format are invalid and raise ValueError."
    nonneg = "Each component is a non-negative integer written in decimal digits"
    q_empty = ("What should parse_duration return for the empty string?", ["Raise ValueError", "Return 0"])
    q_case = ("Are uppercase unit letters (e.g. '1H') accepted?",
              ["Accept uppercase units (case-insensitive)", "Reject uppercase units: raise ValueError"])
    q_ws = ("Should leading/trailing whitespace around the duration be accepted?",
            ["Accept and ignore surrounding whitespace", "Reject: raise ValueError"])
    amb = lambda q: verdict("ambiguous", "med", "the specification does not say", "", q[0], q[1])  # noqa: E731
    v1_rules = [
        ({"args": [""], "oracle": {"kind": "raises"}}, amb(q_empty)),
        ({"args": [""], "oracle": {"kind": "exact"}}, amb(q_empty)),
        ({"args": ["1H"]}, amb(q_case)),
        ({"args": ["90m"]}, verdict("rejected", reason="90 minutes is 5400 seconds, not 5000", ref=nonneg)),
    ]
    v2_rules = [
        ({"args": [""], "oracle": {"kind": "raises"}}, verdict("accepted", reason="clarified: empty raises")),
        ({"args": [""], "oracle": {"kind": "exact"}}, verdict("rejected", reason="clarified: empty raises")),
        ({"args": ["1H"]}, verdict("accepted", reason="clarified: case-insensitive units")),
        ({"args": ["90m"]}, verdict("rejected", reason="90 minutes is 5400 seconds, not 5000", ref=nonneg)),
    ]
    default = verdict("accepted", reason="the specification establishes this result", ref=fmt)
    files = {
        "solve__builder.json": solve("builder_r0.py", "regex tokenizer, sum components",
                                     ["empty string is invalid"]),
        "solve__skeptic.json": solve("skeptic_r0.py", "character scanner", ["whitespace ignored", "empty = 0"]),
        "blackbox__builder.json": tests([
            T(["1h30m"], "exact", 5400, ref="1h30m"),
            T(["2h15m10s"], "exact", 8110, ref=order),
            T(["59s"], "exact", 59), T(["0m"], "exact", 0, ref=nonneg),
            T([""], "raises", exception="ValueError", rationale="empty string has no components", ref=fmt),
            T([None], "raises", exception="TypeError", rationale="non-string input"),  # validator rejects
            T(["1h1h"], "raises", exception="ValueError", ref=order),
            T(["5x"], "raises", exception="ValueError", ref=fmt),
            T(["h"], "raises", exception="ValueError", ref=nonneg),
            T(["100h"], "probe", rationale="large hour count"),
            T([], "exact", 1, raw_args='["1h"', rationale="malformed on purpose"),
        ]),
        "blackbox__skeptic.json": tests([
            T(["1h"], "exact", "3600", rationale="wrong output type on purpose"),
            T(["90m"], "exact", 5000, rationale="seeded wrong arithmetic"),
            T([""], "exact", 0, rationale="empty duration is zero"),
            T(["3h"], "exact", 10800), T(["1m1s"], "exact", 61),
            T(["12"], "raises", exception="ValueError", ref=nonneg),
            T(["1.5h"], "raises", exception="ValueError", ref=nonneg),
            T(["-1h"], "raises", exception="ValueError", ref=nonneg),
            T(["999999h"], "exact", 3599996400), T(["0001m"], "exact", 60, ref=nonneg),
        ]),
        "attack__builder.json": tests([
            T(["0s"], "probe", target="Candidate A", rationale="does A accept zero components?"),
            T([" 5m "], "probe", target="Candidate A", rationale="A strips whitespace"),
            T(["1h-"], "raises", exception="ValueError", target="Candidate A", ref=fmt),
        ]),
        "attack__skeptic.json": tests([
            T(["30m1h"], "raises", exception="ValueError", target="Candidate A", ref=order,
              rationale="A does not enforce component order"),
            T(["1H"], "exact", 3600, target="Candidate A", rationale="uppercase hours"),
            T(["1h30"], "raises", exception="ValueError", target="Candidate A", ref=nonneg),
        ]),
        "adjudicate.json": {"by_spec_version": {
            "1": rules("verdicts", "test_label", v1_rules, default),
            "default": rules("verdicts", "test_label", v2_rules, default)}},
        "investigate.json": {"by_spec_version": {
            "1": rules("results", "probe_label", [
                ({"args": ["0s"]}, investigation("test", "exact", 0, reason="zero is non-negative", ref=nonneg)),
                ({"args": [" 5m "]}, investigation("ambiguous", reason="whitespace not mentioned", q=q_ws[0],
                                                   opts=q_ws[1]))], investigation("unresolved")),
            "default": rules("results", "probe_label", [
                ({"args": ["0s"]}, investigation("test", "exact", 0, reason="zero is non-negative", ref=nonneg)),
                ({"args": [" 5m "]}, investigation("test", "raises", exception="ValueError",
                                                   reason="clarified: whitespace is rejected"))],
                investigation("unresolved"))}},
        "crosscheck.json": rules("results", "test_label", [
            ({"args": ["30m1h"]}, cross("raises", exception="ValueError", reason=order))],
            cross("unknown", determinable=False)),
        "spec_conflict.json": NO_CONFLICTS,
        "repair_candidate__builder.json": {"response": {"changed": True, "code_file": "builder_r1.py",
                                                        "explanation": "units are case-insensitive",
                                                        "addressed_failures": [], "root_causes": []}},
        "repair_candidate__skeptic.json": {"response": {"changed": True, "code_file": "skeptic_r1.py",
                                                        "explanation": "empty raises, zero allowed, no strip",
                                                        "addressed_failures": [], "root_causes": []}},
        "synthesize.json": {"response": {
            "decision": "repair", "based_on": ["Candidate A"], "code_file": "synth.py",
            "explanation": "anchored regex enforces h, m, s order; lower-case units; empty string invalid",
            "addressed_failures": ["F1", "F2"],
            "root_causes": [{"description": "component order (h, m, s) was not enforced", "fix": "anchored regex",
                             "failure_labels": ["F1", "F2"]}]}},
        "verify_attack__builder.json": tests([
            T(["1h1m1s1s"], "raises", exception="ValueError", target="Candidate A", ref=order)]),
        "verify_attack__skeptic.json": tests([T(["10m5s"], "exact", 605, target="Candidate A")]),
        "verify_repair.json": {"response": {"changed": False, "code": "", "explanation": "nothing to fix",
                                            "addressed_failures": [], "root_causes": []}},
    }
    write(ROOT / "parse_duration" / "mock", files)


if __name__ == "__main__":
    parse_duration()
    for extra in ("merge_intervals", "top_k_frequent"):
        fn = globals().get(extra)
        if fn:
            fn()
    print("fixtures written")
