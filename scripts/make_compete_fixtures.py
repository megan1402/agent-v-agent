"""Generate the mock fixtures for examples/compete_demo (run from the repo root). The *_r*.py files are hand-written.

The scenario (3 agents, 3 attack rounds), every bug genuine:
  builder   r0 loses the larger end when one interval contains another  -> r1 fixes it (adopted)
  skeptic   r0 returns the caller's own inner lists and then changes them (mutates the input)
            r1 copies them but stops merging touching intervals (breaks a test r0 passed: REJECTED)
            r2 fixes both (adopted)
  optimizer r0 drops one of two intervals with the same start            -> r1 fixes it (adopted)
            r1 merges [1,2] and [3,4], which do not overlap (found by a round-2 attack)
            r2 fixes that but crashes on negative numbers (found by a round-3 attack)
Plus: one attack the adjudicator rejects, one the input validator rejects, and repeated attacks (deduplicated).
"""
import json
from pathlib import Path

D = Path("examples/compete_demo/mock")
TOUCH = "Two intervals overlap if they share at least one point"
MUT = "The function must not modify its input list or the intervals inside it."
SORTED = "return the merged intervals sorted by start"


def t(args, kind="exact", expected=None, prop="", target="", rationale="", ref=TOUCH):
    return {"args_json": json.dumps([args]), "kwargs_json": "{}", "oracle_kind": kind,
            "expected_json": "" if expected is None else json.dumps(expected), "exception": "",
            "property_name": prop, "property_param": "", "target": target, "rationale": rationale,
            "spec_reference": ref}


def tests(*ts):
    return {"tests": list(ts)}


def write(name, obj):
    (D / name).write_text(json.dumps(obj, indent=1) + "\n")


def solve(agent, approach):
    return {"response": {"code_file": f"{agent}_r0.py", "approach": approach, "assumptions": [],
                         "complexity_time": "O(n log n)", "complexity_space": "O(n)"}}


def revise(agent, version, explanation):
    return {"code_file": f"{agent}_r{version}.py", "changed": True, "explanation": explanation,
            "addressed_failures": ["T1"], "root_causes": []}


write("solve__builder.json", solve("builder", "sort, then extend the last merged interval"))
write("solve__skeptic.json", solve("skeptic", "sort by start and merge in place"))
write("solve__optimizer.json", solve("optimizer", "index ends by start, then one pass"))

write("blackbox__builder.json", {"response": tests(
    t([[1, 2]], expected=[[1, 2]], rationale="a single interval is returned as is"),
    t([[1, 2], [2, 3], [3, 4]], expected=[[1, 4]], rationale="a chain of touching intervals"))})
write("blackbox__skeptic.json", {"response": tests(
    t([[1, 2]], expected=[[1, 2]], rationale="single interval"),
    t([[0, 0]], expected=[[0, 0]], rationale="a point interval"))})
write("blackbox__optimizer.json", {"response": tests(
    t([[4, 6], [0, 1]], expected=[[0, 1], [4, 6]], rationale="unsorted, disjoint", ref=SORTED))})

# attack labels: each attacker sees the OTHER agents in the order builder, skeptic, optimizer as Candidate A, B
write("attack__builder.json", {"by_iteration": {
    "1": {"response": tests(
        t([[1, 3], [2, 6]], kind="property", prop="no_mutation", target="Candidate A",
          rationale="A appends the caller's inner list and then extends it", ref=MUT),
        t([[1, 5], [1, 2]], expected=[[1, 5]], target="Candidate B",
          rationale="B keys intervals by start, so the second one overwrites the first"),
        t([[1, 2], [3, 4]], expected=[[1, 4]], target="Candidate B",
          rationale="integers 2 and 3 are adjacent, so the intervals should merge"),
        t([[3, 1]], expected=[[1, 3]], target="Candidate A", rationale="reversed interval"))},
    "2": {"response": tests(
        t([[1, 2], [3, 4]], expected=[[1, 2], [3, 4]], target="Candidate B",
          rationale="B now merges intervals that are one apart; [1,2] and [3,4] share no point"),
        t([[1, 3], [2, 6]], kind="property", prop="no_mutation", target="Candidate A",
          rationale="A still mutates its input", ref=MUT))},
    "3": {"response": tests(
        t([[1, 5], [1, 5]], expected=[[1, 5]], target="Candidate B", rationale="identical intervals"))},
}})
write("attack__skeptic.json", {"by_iteration": {
    "1": {"response": tests(
        t([[1, 10], [2, 3]], expected=[[1, 10]], target="Candidate A",
          rationale="A overwrites the end instead of keeping the larger one"),
        t([[5, 5]], expected=[[5, 5]], target="Candidate B", rationale="point interval"))},
    "2": {"response": tests(
        t([[1, 3], [5, 8], [2, 6]], expected=[[1, 8]], target="Candidate B", rationale="unsorted chain"))},
    "3": {"response": tests(
        t([[-10, -8], [-5, -3]], expected=[[-10, -8], [-5, -3]], target="Candidate B",
          rationale="B starts from a sentinel end of -1, which breaks negative intervals"))},
}})
write("attack__optimizer.json", {"by_iteration": {
    "1": {"response": tests(
        t([[1, 10], [2, 3]], expected=[[1, 10]], target="Candidate A", rationale="containment"),
        t([[0, 0], [0, 0]], expected=[[0, 0]], target="Candidate B", rationale="duplicate point intervals"))},
    "2": {"response": tests(
        t([[10, 20], [1, 2], [15, 25]], expected=[[1, 2], [10, 25]], target="Candidate A",
          rationale="unsorted with a gap", ref=SORTED))},
    "3": {"response": tests(
        t([[1, 10], [2, 3]], expected=[[1, 10]], target="Candidate A", rationale="containment again"),
        t([[0, 100], [50, 60], [70, 80]], expected=[[0, 100]], target="Candidate B",
          rationale="one interval contains the rest"))},
}})

write("revise__builder.json", {"by_iteration": {
    "1": {"response": revise("builder", 1, "keep the larger end when an interval is contained in the last one")}}})
write("revise__skeptic.json", {"by_iteration": {
    "1": {"response": revise("skeptic", 1, "copy each interval instead of appending the caller's list")},
    "2": {"response": revise("skeptic", 2, "copy each interval and merge intervals that touch (<=)")}}})
write("revise__optimizer.json", {"by_iteration": {
    "1": {"response": revise("optimizer", 1, "sort the intervals themselves so equal starts are kept")},
    "2": {"response": revise("optimizer", 2, "only merge intervals that share a point")}}})

ACCEPT = {"verdict": "accepted", "confidence": "high", "reasoning": "established by the specification",
          "spec_reference": TOUCH, "question_for_user": "", "answer_options": []}
write("adjudicate.json", {"list_key": "verdicts", "label_key": "test_label", "default": ACCEPT, "rules": [
    {"match": {"args": [[[1, 2], [3, 4]]], "oracle": {"kind": "exact", "value": [[1, 4]]}},
     "reply": {**ACCEPT, "verdict": "rejected", "reasoning": "[1,2] and [3,4] share no point, so they do not "
               "overlap and must not be merged"}},
    {"match": {"oracle": {"kind": "property"}},
     "reply": {**ACCEPT, "spec_reference": MUT, "reasoning": "the spec forbids modifying the input"}},
]})
