"""Helpers to write mock-provider fixture JSON files (used by scripts/make_fixtures.py).

Fixtures are plain JSON consumed by ava.providers.mock; this module only makes them less tedious to
write. Generated files are committed; re-run ``python scripts/make_fixtures.py`` after editing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def T(args: list[Any], kind: str, expected: Any = None, exception: str = "", prop: str = "", param: str = "",
      target: str = "", rationale: str = "", ref: str = "", kwargs: dict[str, Any] | None = None,
      raw_args: str | None = None) -> dict[str, str]:
    """One generated test in the LLM output schema (GenTest)."""
    return {"args_json": raw_args if raw_args is not None else json.dumps(args),
            "kwargs_json": json.dumps(kwargs or {}), "oracle_kind": kind,
            "expected_json": "" if kind != "exact" else json.dumps(expected), "exception": exception,
            "property_name": prop, "property_param": param, "target": target,
            "rationale": rationale or f"{kind} test", "spec_reference": ref}


def verdict(v: str, conf: str = "high", reason: str = "", ref: str = "", q: str = "",
            opts: list[str] | None = None) -> dict[str, Any]:
    return {"verdict": v, "confidence": conf, "reasoning": reason or v, "spec_reference": ref,
            "question_for_user": q, "answer_options": opts or []}


def solve(code_file: str, approach: str, assumptions: list[str] | None = None) -> dict[str, Any]:
    return {"response": {"code_file": code_file, "approach": approach, "assumptions": assumptions or [],
                         "complexity_time": "O(n)", "complexity_space": "O(n)"}}


def tests(items: list[dict[str, str]]) -> dict[str, Any]:
    return {"response": {"tests": items}}


def rules(list_key: str, label_key: str, rule_list: list[tuple[dict[str, Any], dict[str, Any]]],
          default: dict[str, Any] | None) -> dict[str, Any]:
    return {"list_key": list_key, "label_key": label_key, "default": default,
            "rules": [{"match": m, "reply": r} for m, r in rule_list]}


def investigation(resolution: str, kind: str = "none", expected: Any = None, exception: str = "",
                  reason: str = "", ref: str = "", q: str = "", opts: list[str] | None = None,
                  conf: str = "high") -> dict[str, Any]:
    return {"resolution": resolution, "oracle_kind": kind,
            "expected_json": "" if kind != "exact" else json.dumps(expected), "exception": exception,
            "property_name": "", "property_param": "", "confidence": conf, "reasoning": reason or resolution,
            "spec_reference": ref, "question_for_user": q, "answer_options": opts or []}


def cross(kind: str, expected: Any = None, exception: str = "", determinable: bool = True,
          reason: str = "") -> dict[str, Any]:
    return {"determinable": determinable, "expected_kind": kind,
            "expected_json": "" if kind != "exact" else json.dumps(expected), "exception": exception,
            "reasoning": reason or "derived independently from the specification", "spec_reference": ""}


NO_CONFLICTS = rules("conflicts", "test_label", [], {"conflict": False, "question": "", "options": [],
                                                      "spec_reference": ""})


def write(directory: Path, files: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (directory / name).write_text(json.dumps(data, indent=1) + "\n")
