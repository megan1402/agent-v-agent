"""Generate the mock fixtures for examples/bughunt (run from the repo root). repaired.py is hand-written."""
import json
from pathlib import Path

D = Path("examples/bughunt/mock")
EMPTY_ONE = "A duration is one or more components."
TRAILING = "Any other string, including one with leading or trailing characters, is invalid and raises ValueError."
ORDER = "Components appear in the order h, m, s, and each unit appears at most once."
NONNEG = "Each component is a non-negative integer written in decimal digits"
COMPONENT = "Each component is a non-negative integer written in decimal digits, immediately followed by a unit letter"


def t(arg, kind, expected="", exception="", target="", rationale="", ref="", args_json=None):
    return {"args_json": args_json if args_json is not None else json.dumps([arg]), "kwargs_json": "{}",
            "oracle_kind": kind, "expected_json": expected, "exception": exception, "property_name": "",
            "property_param": "", "target": target, "rationale": rationale, "spec_reference": ref}


def write(name, obj):
    (D / name).write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n")


write("blackbox__builder.json", {"response": {"tests": [
    t("1h30m", "exact", "5400", rationale="documented example", ref=">>> parse_duration(\"1h30m\")"),
    t("0s", "exact", "0", rationale="zero is a non-negative integer", ref=NONNEG),
    t("1h1m1s", "exact", "3661", rationale="all three units", ref=ORDER),
    t("30m1h", "raises", exception="ValueError", rationale="units out of order", ref=ORDER),
    t("", "raises", exception="ValueError", rationale="no components at all", ref=EMPTY_ONE),
    t("90m", "exact", "5400", rationale="minutes are not limited to 59", ref=NONNEG),
    t("1h", "exact", "3601", rationale="one hour", ref="\"h\" (hours)"),
]}})
write("blackbox__skeptic.json", {"response": {"tests": [
    t("1h\n", "raises", exception="ValueError", rationale="trailing newline is a trailing character", ref=TRAILING),
    t(" 1h", "raises", exception="ValueError", rationale="leading space", ref=TRAILING),
    t("1H", "raises", exception="ValueError", rationale="unit letters are lowercase", ref="\"h\" (hours)"),
    t("٣s", "raises", exception="ValueError", rationale="Arabic-Indic digit three is not an ASCII digit",
      ref="written in decimal digits"),
    t("99999999999999999999h", "probe", rationale="very large component"),
    t("", "raises", exception="ValueError", rationale="empty string", ref=EMPTY_ONE),
]}})
write("attack__builder.json", {"response": {"tests": [
    t("45s\n", "raises", exception="ValueError", target="Candidate A",
      rationale="`$` in the pattern also matches just before a trailing newline", ref=TRAILING),
    t("1h\n", "raises", exception="ValueError", target="Candidate A", rationale="same `$` problem", ref=TRAILING),
    t(None, "raises", exception="ValueError", target="Candidate A", rationale="broken JSON", args_json="[\"1h"),
]}})
write("attack__skeptic.json", {"response": {"tests": [
    t("0h0m0s", "raises", exception="ValueError", target="Candidate A",
      rationale="a zero duration should be rejected", ref="non-negative integer"),
    t("\n", "raises", exception="ValueError", target="Candidate A",
      rationale="`$` matches before the newline and every group is optional", ref=TRAILING),
]}})

ACCEPT = {"verdict": "accepted", "confidence": "high", "reasoning": "the specification establishes this result",
          "spec_reference": ORDER, "question_for_user": "", "answer_options": [],
          "requirement_basis": "explicit", "premises": [], "derivation": ""}


def accept(ref, conf="high", why="the specification establishes this result", basis="explicit", premises=(),
           derivation=""):
    return {**ACCEPT, "spec_reference": ref, "confidence": conf, "reasoning": why, "requirement_basis": basis,
            "premises": list(premises), "derivation": derivation}


def rules(v2):
    r = [
        {"match": {"args": ["1h"], "oracle": {"kind": "exact"}},
         "reply": {"verdict": "rejected", "confidence": "high", "reasoning": "one hour is 3600 seconds, not 3601",
                   "spec_reference": "\"h\" (hours)", "question_for_user": "", "answer_options": []}},
        {"match": {"args": ["0h0m0s"]},
         "reply": {"verdict": "rejected", "confidence": "high", "reasoning": "zero is a non-negative integer, so "
                   "0h0m0s is valid and the spec gives no reason to reject it", "spec_reference": NONNEG,
                   "question_for_user": "", "answer_options": []}},
        {"match": {"args": [""]}, "reply": accept(EMPTY_ONE, why="the empty string has no component")},
        {"match": {"args": ["1h\n"]}, "reply": accept(TRAILING, why="a trailing newline is a trailing character")},
        # derived: follows from two clauses, each quoted word for word
        {"match": {"args": ["45s\n"]}, "reply": accept(
            TRAILING, why="the newline is not part of any component", basis="derived", premises=[COMPONENT, TRAILING],
            derivation="A newline is neither a digit nor a unit letter, so after the component '45s' it is a "
                       "trailing character; strings with trailing characters are invalid and raise ValueError.")},
        # inferred: the adjudicator grounds it in a convention, not in the docstring
        {"match": {"args": ["\n"]}, "reply": accept(
            "whitespace-only input is not a valid duration", basis="inferred",
            why="parsers conventionally reject whitespace-only input")},
    ]
    if v2:
        r.append({"match": {"args": ["٣s"]}, "reply": accept(
            "only the ASCII digits 0-9", why="the developer clarified that only ASCII digits are decimal digits")})
    else:
        r.append({"match": {"args": ["٣s"]}, "reply": {
            "verdict": "ambiguous", "confidence": "med", "reasoning": "'decimal digits' does not say whether "
            "non-ASCII digits such as Arabic-Indic three count", "spec_reference": "written in decimal digits",
            "question_for_user": "Do 'decimal digits' include non-ASCII digits such as '٣' (Arabic-Indic "
            "three)?", "answer_options": ["No: only the ASCII digits 0-9; anything else raises ValueError",
                                          "Yes: any Unicode decimal digit"]}})
    return {"list_key": "verdicts", "label_key": "test_label", "default": ACCEPT, "rules": r}


write("adjudicate.json", {"by_spec_version": {"1": rules(False), "default": rules(True)}})


def cross(arg, ref):
    return {"match": {"args": [arg]}, "reply": {"determinable": True, "expected_kind": "raises", "expected_json": "",
                                                "exception": "ValueError", "reasoning": "derived from the spec",
                                                "spec_reference": ref}}


write("crosscheck.json", {"list_key": "results", "label_key": "test_label",
                          "default": {"determinable": False, "expected_kind": "unknown", "expected_json": "",
                                      "exception": "", "reasoning": "not determined", "spec_reference": ""},
                          "rules": [cross("", EMPTY_ONE), cross("1h\n", TRAILING), cross("45s\n", TRAILING),
                                    cross("\n", EMPTY_ONE),
                                    cross("٣s", "only the ASCII digits 0-9")]})
write("spec_conflict.json", {"list_key": "conflicts", "label_key": "test_label",
                             "default": {"conflict": False, "question": "", "options": [], "spec_reference": ""},
                             "rules": []})
write("investigate.json", {"list_key": "results", "label_key": "probe_label",
                           "default": {"resolution": "unresolved", "oracle_kind": "none", "expected_json": "",
                                       "exception": "", "property_name": "", "property_param": "",
                                       "confidence": "low", "reasoning": "not settled by the spec",
                                       "spec_reference": "", "question_for_user": "", "answer_options": []},
                           "rules": []})
write("verify_repair.json", {"response": {
    "changed": True, "code_file": "repaired.py",
    "explanation": "Use fullmatch (a `$` anchor also matches before a trailing newline), reject the empty string "
                   "(every group is optional, so the pattern matches it), and accept only ASCII digits.",
    "addressed_failures": ["F1", "F2", "F3", "F4"],
    "root_causes": [{"description": "the pattern accepts strings the specification rejects",
                     "fix": "fullmatch with an explicit non-empty check",
                     "failure_labels": ["F1", "F2", "F3", "F4"]}]}})
print(sorted(p.name for p in D.iterdir()))
