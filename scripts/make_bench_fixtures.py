"""Mock fixtures for the benchmark proof run (3 HumanEval+ tasks). Regenerate:

    .venv/bin/python scripts/make_bench_fixtures.py

Seeded so that configurations differ: the builder's FIRST sample of HumanEval/0 is wrong (catchable by its
own tests), the skeptic's HumanEval/1 ignores spaces (caught by the docstring example), and later samples /
self-repairs are correct. Nothing here comes from the hidden tests or the reference solutions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fixtures_lib import NO_CONFLICTS, T, cross, investigation, rules, tests, verdict, write

OUT = Path(__file__).resolve().parents[1] / "bench" / "mock"

HAS_CLOSE_BUGGY = '''from typing import List


def has_close_elements(numbers: List[float], threshold: float) -> bool:
    # only compares neighbours in the ORIGINAL order (bug)
    return any(abs(a - b) < threshold for a, b in zip(numbers, numbers[1:]))
'''
HAS_CLOSE = '''from typing import List


def has_close_elements(numbers: List[float], threshold: float) -> bool:
    s = sorted(numbers)
    return any(b - a < threshold for a, b in zip(s, s[1:]))
'''
HAS_CLOSE_PAIRS = '''from typing import List


def has_close_elements(numbers: List[float], threshold: float) -> bool:
    return any(abs(numbers[i] - numbers[j]) < threshold
               for i in range(len(numbers)) for j in range(i + 1, len(numbers)))
'''
PARENS = '''from typing import List


def separate_paren_groups(paren_string: str) -> List[str]:
    groups, cur, depth = [], [], 0
    for ch in paren_string:
        if ch == " ":
            continue
        cur.append(ch)
        depth += 1 if ch == "(" else -1
        if depth == 0:
            groups.append("".join(cur))
            cur = []
    return groups
'''
PARENS_SPACES = PARENS.replace('''        if ch == " ":
            continue
''', "")
TRUNC = '''def truncate_number(number: float) -> float:
    return number - int(number)
'''
TRUNC_MOD = '''def truncate_number(number: float) -> float:
    return number % 1.0
'''


def common(blackbox_b: list[dict[str, Any]], blackbox_s: list[dict[str, Any]], attack: list[dict[str, Any]],
           fixed_code: str) -> dict[str, Any]:
    return {
        "blackbox__builder.json": tests(blackbox_b),
        "blackbox__skeptic.json": tests(blackbox_s),
        "attack__builder.json": tests(attack),
        "attack__skeptic.json": tests([]),
        "adjudicate.json": rules("verdicts", "test_label", [], verdict("accepted", reason="follows the docstring")),
        "investigate.json": rules("results", "probe_label", [], investigation("unresolved")),
        "crosscheck.json": rules("results", "test_label", [], cross("unknown", determinable=False)),
        "spec_conflict.json": NO_CONFLICTS,
        "synthesize.json": {"response": {"decision": "pick", "based_on": ["Candidate A"], "code": "",
                                         "explanation": "the top-ranked candidate passes every mandatory test",
                                         "addressed_failures": [], "root_causes": []}},
        "verify_attack.json": tests([]),
        "verify_repair.json": {"response": {"changed": False, "code": "", "explanation": "nothing to fix",
                                            "addressed_failures": [], "root_causes": []}},
        "repair_candidate.json": {"response": {"changed": True, "code": fixed_code,
                                               "explanation": "fixed the failing case",
                                               "addressed_failures": [], "root_causes": []}},
    }


def main() -> None:
    d = OUT / "HumanEval_0"
    files = common(
        [T([[1.0, 5.0, 1.1], 0.2], "exact", True, rationale="close pair not adjacent in input order"),
         T([[], 1.0], "exact", False), T([[1.0], 1.0], "exact", False)],
        [T([[0.0, 0.5], 0.5], "exact", False, rationale="distance equal to threshold is not closer"),
         T([[2.0, 2.0], 0.1], "exact", True), T([[3.0, 1.0, 2.0], 0.9], "exact", False)],
        [T([[5.0, 1.0, 5.05], 0.1], "exact", True, target="Candidate A")], HAS_CLOSE)
    files["solve__builder.json"] = {"by_iteration": {"0": {"response": {
        "code": HAS_CLOSE_BUGGY, "approach": "neighbour scan", "assumptions": [],
        "complexity_time": "O(n)", "complexity_space": "O(1)"}}, "default": {"response": {
        "code": HAS_CLOSE, "approach": "sort then neighbour scan", "assumptions": [],
        "complexity_time": "O(n log n)", "complexity_space": "O(n)"}}}}
    files["solve__skeptic.json"] = {"response": {"code": HAS_CLOSE_PAIRS, "approach": "all pairs",
                                                 "assumptions": [], "complexity_time": "O(n^2)",
                                                 "complexity_space": "O(1)"}}
    write(d, files)

    d = OUT / "HumanEval_1"
    files = common(
        [T(["()"], "exact", ["()"]), T(["(()) ()"], "exact", ["(())", "()"]), T([""], "exact", [])],
        [T(["( ( ) )"], "exact", ["(())"], rationale="spaces are ignored"),
         T(["(()"], "exact", ["(()"], rationale="unbalanced group kept as is")],  # truly invalid
        [T(["() ()"], "exact", ["()", "()"], target="Candidate A")], PARENS)
    # the adjudicator correctly rejects the invalid test (a true negative for precision/recall)
    files["adjudicate.json"] = rules("verdicts", "test_label", [
        ({"args": ["(()"]}, verdict("rejected", reason="input is not balanced groups; output unspecified"))],
        verdict("accepted", reason="follows the docstring"))
    files["solve__builder.json"] = {"response": {"code": PARENS, "approach": "depth counter", "assumptions": [],
                                                 "complexity_time": "O(n)", "complexity_space": "O(n)"}}
    files["solve__skeptic.json"] = {"response": {"code": PARENS_SPACES, "approach": "depth counter",
                                                 "assumptions": ["input has no spaces"],
                                                 "complexity_time": "O(n)", "complexity_space": "O(n)"}}
    write(d, files)

    d = OUT / "HumanEval_2"
    files = common([T([1.25], "exact", 0.25), T([7.0], "exact", 0.0)],
                   [T([0.5], "exact", 0.5), T([2.75], "exact", 0.75),
                    # truly invalid: -1.5 violates the dataset's input contract (number > 0). The builder
                    # passes it, so it is not disputed and the mock adjudicator wrongly accepts it (a false
                    # positive)
                    T([-1.5], "exact", -0.5, rationale="decimal part keeps the sign")],
                   [T([10.125], "exact", 0.125)], TRUNC)
    files["solve__builder.json"] = {"response": {"code": TRUNC, "approach": "subtract int part",
                                                 "assumptions": [], "complexity_time": "O(1)",
                                                 "complexity_space": "O(1)"}}
    files["solve__skeptic.json"] = {"response": {"code": TRUNC_MOD, "approach": "modulo 1", "assumptions": [],
                                                 "complexity_time": "O(1)", "complexity_space": "O(1)"}}
    write(d, files)
    print("bench fixtures written to", OUT)


if __name__ == "__main__":
    main()
