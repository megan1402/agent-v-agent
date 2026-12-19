"""All Pydantic data models (section 4 of the spec).

Values that cross the candidate boundary (test inputs, expected values, raw outputs)
are JSON with tagged forms for tuple/set/bytes; see ``ava.execution.harness``.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- enums


class Phase(StrEnum):
    BLACKBOX = "blackbox"
    ATTACK = "attack"
    VERIFICATION = "verification"
    INVESTIGATION = "investigation"
    USER = "user"


class TestStatus(StrEnum):
    __test__ = False
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    AMBIGUOUS = "ambiguous"
    DISPUTED = "disputed"
    UNRESOLVED = "unresolved"


class Trust(StrEnum):
    TRUSTED = "trusted"
    DETERMINISTIC = "deterministic"
    LLM_ADJUDICATED = "llm_adjudicated"
    SELF_ACCEPTED = "self_accepted"  # baseline workflows only: accepted without any adjudicator


class ExecStatus(StrEnum):
    PASSED = "passed"
    WRONG_OUTPUT = "wrong_output"
    UNEXPECTED_EXCEPTION = "unexpected_exception"
    TIMEOUT = "timeout"
    RESOURCE_LIMIT = "resource_limit"
    INFRA_ERROR = "infra_error"


class RunStateName(StrEnum):
    INTAKE = "INTAKE"
    GENERATE = "GENERATE"
    ATTACK = "ATTACK"
    EXECUTE = "EXECUTE"
    ADJUDICATE = "ADJUDICATE"
    AWAITING_CLARIFICATION = "AWAITING_CLARIFICATION"
    REVISE_SPEC = "REVISE_SPEC"
    REPAIR_CANDIDATES = "REPAIR_CANDIDATES"
    EVALUATE = "EVALUATE"
    SYNTHESIZE = "SYNTHESIZE"
    VERIFY = "VERIFY"
    VERIFY_ATTACK = "VERIFY_ATTACK"
    REPAIR = "REPAIR"
    DONE = "DONE"
    DONE_WITH_FAILURES = "DONE_WITH_FAILURES"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


FINAL_STATES = {
    RunStateName.DONE,
    RunStateName.DONE_WITH_FAILURES,
    RunStateName.BUDGET_EXHAUSTED,
    RunStateName.FAILED,
}

# --------------------------------------------------------------------------- oracles


class ExactOracle(BaseModel):
    kind: Literal["exact"] = "exact"
    value: Any = None


class RaisesOracle(BaseModel):
    kind: Literal["raises"] = "raises"
    exception: str


class PropertyOracle(BaseModel):
    kind: Literal["property"] = "property"
    name: Literal["no_mutation", "max_time_ms"]
    param: Optional[float] = None


class CheckerOracle(BaseModel):
    kind: Literal["checker"] = "checker"


class ProbeOracle(BaseModel):
    kind: Literal["probe"] = "probe"


Oracle = Annotated[
    Union[ExactOracle, RaisesOracle, PropertyOracle, CheckerOracle, ProbeOracle],
    Field(discriminator="kind"),
]


# --------------------------------------------------------------------------- tests


class TestInput(BaseModel):
    __test__ = False
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)


class Adjudication(BaseModel):
    verdict: Literal["accepted", "rejected", "ambiguous"]
    confidence: Literal["low", "med", "high"] = "high"
    reasoning: str = ""
    spec_reference: str = ""
    question_for_user: Optional[str] = None
    answer_options: list[str] = Field(default_factory=list)
    adjudicator_model: str = ""
    layer: Literal["trusted", "deterministic", "llm", "crosscheck", "investigation"] = "llm"
    spec_version: int = 1
    # bug-hunt mode only (empty elsewhere): how the expected behaviour follows from the spec
    requirement_basis: str = ""
    premises: list[str] = Field(default_factory=list)
    derivation: str = ""


def canonical_json(value: Any) -> str:
    """Deterministic JSON used for hashing and equality of tagged values."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_test_id(inp: TestInput, oracle: BaseModel) -> str:
    """Stable id: hash of normalized input + oracle."""
    payload = canonical_json({"input": inp.model_dump(), "oracle": oracle.model_dump()})
    return "t" + hashlib.sha256(payload.encode()).hexdigest()[:12]


class TestCase(BaseModel):
    # pytest must not try to collect this class
    __test__ = False

    id: str = ""
    author: str
    phase: Phase
    target_candidate: Optional[str] = None
    input: TestInput
    oracle: Oracle
    rationale: str = ""
    spec_reference: str = ""
    status: TestStatus = TestStatus.PENDING
    trust: Trust = Trust.LLM_ADJUDICATED
    adjudication: Optional[Adjudication] = None
    # extensions used by the workflow
    co_discoverers: list[str] = Field(default_factory=list)
    adjudication_history: list[Adjudication] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    derived_from: Optional[str] = None
    probe_outcome: Optional[str] = None
    # why the test is UNRESOLVED (excluded from the suite): every unresolved test records one
    unresolved_reason: str = ""
    crosschecked: bool = False
    spec_version: int = 1
    created_iteration: int = 0

    def model_post_init(self, _ctx: Any) -> None:
        if not self.id:
            self.id = compute_test_id(self.input, self.oracle)

    @property
    def is_probe(self) -> bool:
        return self.oracle.kind == "probe"

    @property
    def mandatory(self) -> bool:
        """Mandatory = trusted + accepted, never probes."""
        return (not self.is_probe) and (
            self.trust == Trust.TRUSTED or self.status == TestStatus.ACCEPTED
        )


# --------------------------------------------------------------------------- spec


class Performance(BaseModel):
    max_ms_per_call: Optional[float] = None
    notes: str = ""


class Clarification(BaseModel):
    id: str
    question: str
    options: list[str] = Field(default_factory=list)
    answer: Optional[str] = None
    affects_test_ids: list[str] = Field(default_factory=list)
    kind: Literal["ambiguous_test", "spec_conflict"] = "ambiguous_test"
    spec_version_from: int = 1
    spec_version_to: Optional[int] = None


class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    version: int = 1
    title: str
    description: str
    function_name: str
    signature: str
    input_requirements: str = ""
    output_requirements: str = ""
    constraints: list[str] = Field(default_factory=list)
    performance: Optional[Performance] = None
    float_tolerance: Optional[float] = None
    trusted_tests: list[TestCase] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)
    input_validator: Optional[str] = None
    output_checker: Optional[str] = None
    # inputs whose values do not fit the parameter annotations are outside the spec (set for `ava build`, where
    # AVA chose the signature; off elsewhere so benchmark tasks keep their semantics)
    enforce_param_types: bool = False


# --------------------------------------------------------------------------- candidates & results


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0
    reserved_usd: float = 0.0
    usage_reported_usd: float = 0.0
    latency_ms: float = 0.0
    calls: int = 0
    # why the call produced no usable result ("" when it did): provider error, truncation, invalid output
    failure: str = ""

    def add(self, other: "Usage") -> None:
        self.tokens_in += other.tokens_in
        self.tokens_out += other.tokens_out
        self.reserved_usd += other.reserved_usd
        self.usage_reported_usd += other.usage_reported_usd
        self.latency_ms += other.latency_ms
        self.calls += other.calls


class Complexity(BaseModel):
    time: str = ""
    space: str = ""


class RootCauseClaim(BaseModel):
    description: str
    fix: str = ""
    cluster_keys: list[str] = Field(default_factory=list)
    test_ids: list[str] = Field(default_factory=list)
    confirmed: bool = False


class Candidate(BaseModel):
    id: str
    agent: str
    round: int
    spec_version: int
    code: str
    approach: str = ""
    assumptions: list[str] = Field(default_factory=list)
    complexity: Complexity = Field(default_factory=Complexity)
    parent_ids: list[str] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    origin: Literal["solve", "repair", "synth", "verify_repair", "target", "revise"] = "solve"  # target: code under review
    explanation: str = ""
    root_causes: list[RootCauseClaim] = Field(default_factory=list)


class ExecResult(BaseModel):
    candidate_id: str
    test_id: str
    suite_version: int = 0
    status: ExecStatus
    raw_output_repr: str = ""
    raw_output: Any = None
    exception_type: Optional[str] = None
    message: str = ""
    duration_ms: Optional[float] = None
    note: str = ""
    stdout_path: Optional[str] = None
    stderr_path: Optional[str] = None


class TestSuite(BaseModel):
    __test__ = False
    version: int
    spec_version: int
    test_ids: list[str]


class RankingKey(BaseModel):
    passes_all_trusted: bool
    passes_all_accepted: bool
    accepted_passed: int
    failure_clusters: int

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (int(self.passes_all_trusted), int(self.passes_all_accepted), self.accepted_passed,
                -self.failure_clusters)


class Evaluation(BaseModel):
    candidate_id: str
    spec_version: int
    suite_version: int
    passed: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    clusters: list[str] = Field(default_factory=list)
    ranking: RankingKey


class RejectedRegression(BaseModel):
    candidate_id: str
    against_best: str
    spec_version: int
    suite_version: int
    regressed_tests: list[str]
    reason: str


class Event(BaseModel):
    ts: str
    state: str
    message: str
    usage_usd: float = 0.0  # usage-reported cost so far, when the event was logged


class StageCost(BaseModel):
    reserved_usd: float = 0.0
    usage_reported_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    calls: int = 0
    # failures and retries are part of the bill (see Budget): calls whose result could not be used, provider
    # retries (e.g. HTTP 429) and the time spent waiting for them, attempts whose billing is unknown (charged at
    # their worst case in unconfirmed_usd), and the reasoning tokens inside tokens_out when the API reports them
    failed_calls: int = 0
    retries: int = 0
    retry_wait_s: float = 0.0
    unconfirmed_usd: float = 0.0
    reasoning_tokens: int = 0
    # estimated money actually charged: model cost (+ unconfirmed) of calls to paid providers only; free-tier calls
    # add nothing. usage_reported_usd stays the model cost at list price (comparable across runs and tiers).
    billed_usd: float = 0.0


class BudgetState(BaseModel):
    max_cost_usd: float
    max_total_tokens: int
    reserved_usd: float = 0.0  # currently outstanding reservations
    total_reserved_usd: float = 0.0  # cumulative reservations ("estimated")
    usage_reported_usd: float = 0.0
    # worst-case charge for attempts that failed after the request may have been processed (connection lost,
    # server error, unreadable reply): billing unknown, so counted against the limit as if fully billed
    unconfirmed_usd: float = 0.0
    billed_usd: float = 0.0  # estimated actual bill (see StageCost.billed_usd)
    tokens_in: int = 0
    tokens_out: int = 0
    reserved_tokens: int = 0
    per_stage: dict[str, StageCost] = Field(default_factory=dict)
    per_agent: dict[str, StageCost] = Field(default_factory=dict)
    # competitions: equal spending caps per competitor (empty elsewhere)
    agent_caps_usd: dict[str, float] = Field(default_factory=dict)


class RunState(BaseModel):
    run_id: str
    task_id: str
    task_dir: str
    current_state: RunStateName = RunStateName.INTAKE
    resume_state: Optional[RunStateName] = None
    spec_versions: list[TaskSpec] = Field(default_factory=list)
    suite_versions: list[TestSuite] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    tests: list[TestCase] = Field(default_factory=list)
    results: list[ExecResult] = Field(default_factory=list)
    evaluations: list[Evaluation] = Field(default_factory=list)
    best_candidate_id: Optional[str] = None
    iteration: int = 0
    budget: BudgetState
    events: list[Event] = Field(default_factory=list)
    mode: dict[str, Any] = Field(default_factory=dict)
    agents: list[str] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)
    rejected_regressions: list[RejectedRegression] = Field(default_factory=list)
    synthesis_decisions: list[dict[str, Any]] = Field(default_factory=list)
    failed_steps: list[str] = Field(default_factory=list)
    phase_context: Literal["initial", "verify"] = "initial"
    pending_repair: bool = False
    pending_verify: list[str] = Field(default_factory=list)
    verify_attacks_done: int = 0
    prompt_counter: int = 0
    final_message: str = ""
    attack_labels: dict[str, dict[str, str]] = Field(default_factory=dict)

    # convenience accessors -------------------------------------------------
    @property
    def spec(self) -> TaskSpec:
        return self.spec_versions[-1]

    @property
    def suite(self) -> Optional[TestSuite]:
        return self.suite_versions[-1] if self.suite_versions else None

    def test(self, test_id: str) -> TestCase:
        for t in self.tests:
            if t.id == test_id:
                return t
        raise KeyError(test_id)

    def candidate(self, cid: str) -> Candidate:
        for c in self.candidates:
            if c.id == cid:
                return c
        raise KeyError(cid)

    def all_tests(self) -> list[TestCase]:
        """Trusted tests of the current spec, then generated tests."""
        return list(self.spec.trusted_tests) + list(self.tests)
