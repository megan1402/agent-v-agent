"""Build from a plain request (``ava build "..."``, ``mode["build"]``; the workflow is the full adversarial
pipeline, ``mode["workflow"] == "adversarial"``).

The request is the specification: it goes in verbatim as a ``prompt`` requirement source, and its ``>>>``
examples become trusted tests. The only extra step is at INTAKE: one agent drafts the INTERFACE (function name,
signature, input/output requirements), because the pipeline needs a signature to build and test against.
That draft is labelled in the spec as AVA's choice, not the developer's words, and it is shown before
anything else runs. Everything after INTAKE is the normal adversarial pipeline (solve, black-box tests,
attack, adjudication, clarification questions, repair, synthesis) with no changes.

The developer can fix the interface themselves (``--function`` / ``--signature``); then no draft call is made.
"""

from __future__ import annotations

import ast
import keyword
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, field_validator, model_validator

from ava.config import AppConfig
from ava.hunt import HuntStages
from ava.models import BudgetState, RunState, RunStateName as S, TaskSpec
from ava.stages import FatalRunError
from ava.target import RequirementSource, TargetError, build_spec

STDLIB_ONLY = "Use only the Python standard library."
MAX_REQUEST_CHARS = 20_000
PARAM_TYPES = ("Every argument must match its type in the signature; inputs of other types are outside the "
               "specification (no test may require particular behaviour for them).")


class BuildError(Exception):
    """The request or the interface cannot be used."""


def check_interface(function: str, signature: str) -> str:
    """A plain, synchronous ``def name(...)`` header for ``function``; returns it normalised."""
    if not function.isidentifier() or keyword.iskeyword(function) or function.startswith("_"):
        raise BuildError(f"{function!r} is not a usable public function name")
    sig = signature.strip().rstrip(":").strip()
    try:
        tree = ast.parse(sig + ":\n    pass\n")
    except SyntaxError as e:
        raise BuildError(f"the signature {signature!r} is not valid Python: {e.msg}") from e
    node = tree.body[0] if len(tree.body) == 1 else None
    if not isinstance(node, ast.FunctionDef) or node.decorator_list:
        raise BuildError(f"the signature must be a plain 'def {function}(...)' header, got {signature!r}")
    if node.name != function:
        raise BuildError(f"the signature defines {node.name}(), not {function}()")
    return sig


class DraftOut(BaseModel):
    """The interface an agent proposes for a plain request. Validated, so a bad draft is retried once."""

    function_name: str
    signature: str
    title: str
    input_requirements: str
    output_requirements: str
    assumptions: list[str]

    @field_validator("title")
    @classmethod
    def _short_title(cls, v: str) -> str:
        return v.strip()[:120] or "Function built from a request"

    @model_validator(mode="after")
    def _valid_interface(self) -> "DraftOut":
        try:
            self.signature = check_interface(self.function_name, self.signature)
        except BuildError as e:
            raise ValueError(str(e)) from e
        return self


DRAFT_SYSTEM = (
    "You turn a developer's plain-language request into the interface of ONE Python function. You do not "
    "write the implementation. Choose a clear snake_case name and a signature with type hints (standard "
    "library types only). If the request names the function or shows calls such as `>>> name(...)`, use "
    "exactly that name and argument order. Do not add requirements the request does not contain: what the "
    "request leaves open is settled later by questions to the developer, so list your interface choices "
    "that the request does not dictate under assumptions.")


def draft_prompt(request: str) -> str:
    return (f"The developer's request (verbatim):\n<<<\n{request}\n>>>\n\nPropose function_name, signature "
            "(a single `def ...(...) -> ...` line, no body), a short title, input_requirements (types and "
            "valid inputs, only as far as the request or the signature implies them), output_requirements, and "
            "assumptions (interface choices the request does not dictate).")


def spec_from_request(request: str, function: str, signature: str, title: str = "", input_req: str = "",
                      output_req: str = "", assumptions: Optional[list[str]] = None,
                      chosen_by: str = "") -> tuple[TaskSpec, list[str]]:
    """The build spec: the request verbatim (authoritative) + the interface, labelled with who chose it."""
    sig = check_interface(function, signature)
    sources = [RequirementSource(kind="prompt", label="developer's request", text=request)]
    try:
        spec, skipped = build_spec(f"build.{function}", title or f"Build {function}()", function, sig, sources)
    except TargetError as e:  # pragma: no cover - only for unknown kinds
        raise BuildError(str(e)) from e
    if chosen_by:
        note = (f"Interface chosen by AVA ({chosen_by}), not written by the developer: the function name and "
                "signature are binding; the input/output notes below only restate the request.")
        if assumptions:
            note += " Interface choices the request does not dictate: " + "; ".join(assumptions)
        spec.description += "\n\n" + note
    spec.output_requirements = output_req
    spec.input_requirements = "\n".join(x for x in (input_req, PARAM_TYPES) if x)
    spec.constraints, spec.enforce_param_types = [STDLIB_ONLY], True
    return spec, skipped


def new_build_state(run_id: str, request: str, cfg: AppConfig, agents: list[str], extra: dict[str, Any],
                    mock_dir: Path, function: Optional[str] = None, signature: Optional[str] = None,
                    output: Optional[Path] = None) -> RunState:
    """A fresh build run. Without a full interface, the spec is a placeholder until INTAKE drafts it."""
    request = request.strip()
    if not request:
        raise BuildError("the request is empty")
    if len(request) > MAX_REQUEST_CHARS:
        raise BuildError(f"the request is longer than {MAX_REQUEST_CHARS} characters")
    if signature and not function:
        try:
            function = ast.parse(signature.strip().rstrip(":") + ":\n    pass\n").body[0].name  # type: ignore[attr-defined]
        except (SyntaxError, IndexError, AttributeError) as e:
            raise BuildError(f"the signature {signature!r} is not a function header") from e
    if function and signature:
        spec, skipped = spec_from_request(request, function, signature)
        drafted = True
    else:
        if function:
            check_interface(function, f"def {function}()")
        spec = TaskSpec(task_id="build.request", title="(interface not drafted yet)", description=request,
                        function_name=function or "", signature="", constraints=[STDLIB_ONLY])
        skipped, drafted = [], False
    mode = {"workflow": "adversarial", "build": True, "request": request, "interface_drafted": drafted,
            "requested_function": function or "", "skipped_examples": skipped,
            "output_file": str(output.resolve()) if output else "", "budget_usd": cfg.max_cost_usd,
            "mock_dir": str(Path(mock_dir).resolve()), **extra}
    return RunState(run_id=run_id, task_id=spec.task_id, task_dir=str(Path.cwd()), spec_versions=[spec],
                    agents=list(agents), mode=mode,
                    budget=BudgetState(max_cost_usd=cfg.max_cost_usd, max_total_tokens=cfg.max_total_tokens))


class BuildStages(HuntStages):
    """``build`` adds an interface draft to INTAKE; every other workflow passes straight through."""

    @property
    def building(self) -> bool:
        return bool(self.mode.get("build"))

    async def intake(self) -> S:
        nxt = await super().intake()  # model checks first: a broken key should fail before any spend
        if not self.building or self.mode.get("interface_drafted"):
            return nxt
        drafter = self.state.agents[0]
        request = self.mode["request"]
        out, _ = await self.llm.call(drafter, "draft", DRAFT_SYSTEM,
                                     draft_prompt(request), DraftOut, meta={"iteration": 0})
        if out is None:
            raise FatalRunError(f"{drafter} could not draft a valid interface for the request")
        wanted = self.mode.get("requested_function")
        if wanted and out.function_name != wanted:
            raise FatalRunError(f"{drafter} drafted {out.function_name}() but you asked for {wanted}()")
        try:
            spec, skipped = spec_from_request(request, out.function_name, out.signature, out.title,
                                              out.input_requirements, out.output_requirements, out.assumptions,
                                              chosen_by=drafter)
        except BuildError as e:
            raise FatalRunError(str(e)) from e
        self.state.spec_versions[0] = spec
        self.state.task_id = spec.task_id
        self.store.save_spec(spec)
        self.mode["interface_drafted"], self.mode["skipped_examples"] = True, skipped
        self.mode["interface_assumptions"] = out.assumptions
        self.log(f"interface drafted by {drafter}: {spec.signature}"
                 + (f" ({len(spec.trusted_tests)} example(s) from your request as trusted tests)"
                    if spec.trusted_tests else ""))
        for a in out.assumptions:
            self.log(f"  assumption: {a}")
        return nxt
