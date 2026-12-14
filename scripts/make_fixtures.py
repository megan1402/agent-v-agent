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


def merge_intervals() -> None:
    touch = "intervals that touch (the end of one equals the start of the other) are merged"
    nomut = "The function must not modify its input list or the intervals inside it."
    overlap = "Two intervals overlap if they share at least one point"
    accept = verdict("accepted", reason="established by the specification", ref=overlap)
    files = {
        "solve__builder.json": solve("builder_r0.py", "sort then sweep"),
        "solve__skeptic.json": solve("skeptic_r0.py", "sorted copy then sweep"),
        "blackbox__builder.json": tests([
            T([[[1, 10], [2, 3]]], "exact", [[1, 10]], rationale="nested interval", ref=overlap),
            T([[[1, 2]]], "exact", [[1, 2]]),
            T([[[1, 2], [1, 2]]], "exact", [[1, 2]], rationale="duplicates"),
            T([[[0, 0], [0, 0]]], "exact", [[0, 0]], rationale="degenerate touching", ref=touch),
            T([[[2, 1]]], "raises", exception="ValueError", rationale="start > end"),  # validator rejects
            T([[[2, 4], [1, 3]]], "property", prop="no_mutation", ref=nomut),
            T([[[-5, -1], [-3, 2]]], "probe", rationale="negative bounds"),
        ]),
        "blackbox__skeptic.json": tests([
            T([[[1, 2], [3, 4]]], "exact", [[1, 4]], rationale="adjacent integers form one run"),  # wrong
            T([[[1, 3], [2, 6]]], "exact", [[1, 6]]),
            T([[[1, 4], [4, 5]]], "exact", [[1, 5]], ref=touch),  # duplicate of a trusted test
            T([[[1, 2]]], "exact", [[1, 2]]),  # duplicate of builder's test (co-discoverer)
            T([[[1, 3]]], "exact", [1, 3], rationale="wrong output type on purpose"),
        ]),
        "attack__builder.json": tests([
            T([[[1, 2], [2, 3]]], "exact", [[1, 3]], target="Candidate A", ref=touch,
              rationale="A uses < instead of <="),
        ]),
        "attack__skeptic.json": tests([
            T([[[9, 10], [1, 2], [5, 6]]], "property", prop="no_mutation", target="Candidate A", ref=nomut,
              rationale="A sorts in place"),
        ]),
        "adjudicate.json": rules("verdicts", "test_label", [
            ({"args": [[[1, 2], [3, 4]]]}, verdict("accepted", "med", "adjacent integer intervals are contiguous")),
        ], accept),
        "investigate.json": rules("results", "probe_label", [], investigation("unresolved")),
        "crosscheck.json": rules("results", "test_label", [
            ({"args": [[[1, 10], [2, 3]]]}, cross("exact", [[1, 10]], reason=overlap)),
            ({"args": [[[1, 2], [3, 4]]]}, cross("exact", [[1, 2], [3, 4]],
                                                  reason="[1,2] and [3,4] share no point and do not touch")),
        ], cross("unknown", determinable=False)),
        "spec_conflict.json": NO_CONFLICTS,
        "synthesize.json": {"response": {
            "decision": "combine", "based_on": ["Candidate A", "Candidate B"], "code_file": "synth.py",
            "explanation": "take max() of ends for nested intervals and merge touching intervals",
            "addressed_failures": ["F1"], "root_causes": []}},
        "verify_attack__builder.json": {"by_iteration": {
            "0": tests([T([[[1, 5], [2, 3]]], "exact", [[1, 5]], target="Candidate A", ref=overlap)]),
            "default": tests([T([[[1, 1]]], "exact", [[1, 1]], target="Candidate A")])}},
        "verify_attack__skeptic.json": {"by_iteration": {
            "0": tests([T([[[10, 20], [0, 5], [5, 10]]], "exact", [[0, 20]], target="Candidate A", ref=touch)]),
            "default": tests([T([[[1, 3], [0, 0], [3, 3]]], "exact", [[0, 0], [1, 3]], target="Candidate A")])}},
        "verify_repair.json": {"response": {
            "changed": True, "code_file": "repair_1.py",
            "explanation": "copy before sorting, merge touching intervals with <=, keep the max end",
            "addressed_failures": [], "root_causes": []}},
    }
    write(ROOT / "merge_intervals" / "mock", files)


def top_k_frequent() -> None:
    ties = "Elements with equal frequency may appear in any order"
    big = list(range(1500)) * 2 + [7] * 5
    files = {
        "solve__builder.json": solve("builder_r0.py", "Counter.most_common"),
        "solve__skeptic.json": solve("skeptic_r0.py", "count then sort by (-count, value)"),
        "blackbox__builder.json": tests([
            T([[1, 1, 1, 2, 2, 3], 2], "checker"),  # duplicate of a trusted test
            T([[4, 4, 5, 5, 6], 1], "exact", [4], rationale="tie: either 4 or 5", ref=ties),  # -> checker
            T([[1, 1, 2], 1], "exact", [2], rationale="wrong on purpose"),  # trusted checker rejects
            T([[5, 5, 5], 1], "exact", [5]),
            T([[1, 2, 3], 3], "checker"),
            T([[1, 2], 3], "checker", rationale="k larger than distinct count"),  # validator rejects
            T([big, 5], "property", prop="max_time_ms", param="1000", rationale="performance"),
        ]),
        "blackbox__skeptic.json": tests([
            T([[-1, -1, 2], 1], "exact", [-1]),
            T([[0], 1], "checker"),
            T([[3, 3, 1, 1, 2], 2], "exact", [3, 1], ref=ties),
            T([[1, 2, 2], 1], "property", prop="no_mutation"),
        ]),
        "attack__builder.json": tests([T([[9, 8, 7], 2], "probe", target="Candidate A",
                                         rationale="tie-breaking differs")]),
        "attack__skeptic.json": tests([T([[2, 2, 1, 1, 3], 2], "exact", [1, 2], target="Candidate A", ref=ties)]),
        "adjudicate.json": rules("verdicts", "test_label", [],
                                 verdict("accepted", reason="established by the specification", ref=ties)),
        # An over-eager investigator picks one tied output as an exact value; ava must turn it into a
        # checker test because the task declares several acceptable outputs.
        "investigate.json": rules("results", "probe_label", [], investigation(
            "test", "exact", [9, 8], reason="all three tie; first two in input order")),
        "crosscheck.json": rules("results", "test_label", [], cross("unknown", determinable=False)),
        "spec_conflict.json": NO_CONFLICTS,
        "synthesize.json": {"response": {"decision": "pick", "based_on": ["Candidate A"], "code": "",
                                         "explanation": "Candidate A passes every mandatory test; no change needed",
                                         "addressed_failures": [], "root_causes": []}},
        "verify_attack__builder.json": tests([T([[1, 1, 2, 2, 3, 3], 3], "checker", target="Candidate A")]),
        "verify_attack__skeptic.json": tests([T([[7, 7, 7, 8], 1], "exact", [7], target="Candidate A")]),
        "verify_repair.json": {"response": {"changed": False, "code": "", "explanation": "nothing to fix",
                                            "addressed_failures": [], "root_causes": []}},
    }
    write(ROOT / "top_k_frequent" / "mock", files)


if __name__ == "__main__":
    parse_duration()
    for extra in ("merge_intervals", "top_k_frequent"):
        fn = globals().get(extra)
        if fn:
            fn()
    print("fixtures written")
