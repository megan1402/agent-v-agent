"""The state machine (section 5). The ONLY module that moves a run between states.

Explicit transition table; one handler per state (in stages.py); state.json is saved after every
state. Ctrl-C / task cancellation saves a resumable CANCELLED state.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from ava.budget import Budget, BudgetExceeded, NoPrice
from ava.config import AppConfig, ConfigError
from ava.execution import DockerUnavailable, Runner
from ava.llm import LLM
from ava.models import FINAL_STATES, BudgetState, Event, RunState, RunStateName as S, TaskSpec
from ava.providers.base import Provider
from ava.build import BuildStages
from ava.stages import FatalRunError
from ava.store import RunStore

_ANY = {S.BUDGET_EXHAUSTED, S.CANCELLED, S.FAILED}
TRANSITIONS: dict[S, set[S]] = {
    S.INTAKE: {S.GENERATE} | _ANY,
    S.GENERATE: {S.ATTACK, S.EXECUTE} | _ANY,  # EXECUTE: baseline workflows (no attack)
    S.ATTACK: {S.EXECUTE} | _ANY,
    S.EXECUTE: {S.ADJUDICATE} | _ANY,
    S.ADJUDICATE: {S.EXECUTE, S.AWAITING_CLARIFICATION, S.REPAIR_CANDIDATES, S.EVALUATE} | _ANY,
    S.AWAITING_CLARIFICATION: {S.REVISE_SPEC, S.CANCELLED},
    S.REVISE_SPEC: {S.ADJUDICATE} | _ANY,
    S.REPAIR_CANDIDATES: {S.EXECUTE} | _ANY,
    S.EVALUATE: {S.EXECUTE, S.SYNTHESIZE, S.REPAIR, S.DONE, S.DONE_WITH_FAILURES,
                 S.GENERATE, S.REPAIR_CANDIDATES,  # baseline workflows; competitions revise via REPAIR_CANDIDATES
                 S.ATTACK} | _ANY,  # competitions: the next attack round on the revised versions
    S.SYNTHESIZE: {S.VERIFY} | _ANY,
    S.VERIFY: {S.VERIFY_ATTACK} | _ANY,
    S.VERIFY_ATTACK: {S.EXECUTE} | _ANY,
    S.REPAIR: {S.VERIFY, S.DONE_WITH_FAILURES} | _ANY,
    S.CANCELLED: set(),  # resume restores resume_state
    S.DONE: set(), S.DONE_WITH_FAILURES: set(), S.BUDGET_EXHAUSTED: set(), S.FAILED: set(),
}
PAUSED = {S.AWAITING_CLARIFICATION, S.CANCELLED}


class IllegalTransition(Exception):
    pass


def new_state(run_id: str, spec: TaskSpec, task_dir: Path, cfg: AppConfig, agents: list[str],
              mode: dict[str, object]) -> RunState:
    return RunState(run_id=run_id, task_id=spec.task_id, task_dir=str(task_dir), spec_versions=[spec],
                    agents=agents, mode=dict(mode),
                    budget=BudgetState(max_cost_usd=cfg.max_cost_usd, max_total_tokens=cfg.max_total_tokens))


class Orchestrator:
    """Drives one run until it reaches a final or paused state."""

    def __init__(self, state: RunState, store: RunStore, cfg: AppConfig, providers: dict[str, Provider],
                 runner: Callable[[], Awaitable[Runner]], interactive: bool = True,
                 log: Optional[Callable[[str, str], None]] = None) -> None:
        self.state, self.store, self.cfg = state, store, cfg
        self._log = log or (lambda state, msg: None)
        self.budget = Budget(state.budget, cfg.prices)
        self.llm = LLM(cfg, self.budget, providers, record=self._record, concurrency=cfg.concurrency)
        self.stages = BuildStages(state, store, cfg, self.llm, runner, interactive, self.log)
        self.handlers: dict[S, Callable[[], Awaitable[S]]] = {
            S.INTAKE: self.stages.intake, S.GENERATE: self.stages.generate, S.ATTACK: self.stages.attack,
            S.EXECUTE: self.stages.execute, S.ADJUDICATE: self.stages.adjudicate,
            S.REVISE_SPEC: self.stages.revise_spec, S.REPAIR_CANDIDATES: self.stages.repair_candidates,
            S.EVALUATE: self.stages.evaluate, S.SYNTHESIZE: self.stages.synthesize, S.VERIFY: self.stages.verify,
            S.VERIFY_ATTACK: self.stages.verify_attack, S.REPAIR: self.stages.repair,
        }

    # ------------------------------------------------------------------ bookkeeping
    def log(self, msg: str) -> None:
        self.state.events.append(Event(ts=datetime.now().isoformat(timespec="seconds"),
                                       state=self.state.current_state.value, message=msg,
                                       usage_usd=round(self.state.budget.usage_reported_usd, 6)))
        self._log(self.state.current_state.value, msg)

    def _record(self, stage: str, agent: str, data: dict) -> None:
        self.state.prompt_counter += 1
        self.store.save_prompt(self.state.prompt_counter, stage, agent, data)

    def transition(self, new: S, why: str = "") -> None:
        cur = self.state.current_state
        if new not in TRANSITIONS[cur]:
            raise IllegalTransition(f"{cur.value} -> {new.value} is not allowed")
        if new == S.CANCELLED:
            self.state.resume_state = cur
        self.state.current_state = new
        self.log(f"-> {new.value}" + (f": {why}" if why else ""))
        self.store.save_state(self.state)

    # ------------------------------------------------------------------ main loop
    async def run(self) -> S:
        """Run handlers until a final or paused state. Always leaves a saved, consistent state.json."""
        st = self.state
        if st.current_state == S.CANCELLED and st.resume_state:
            st.current_state, st.resume_state = st.resume_state, None
            self.log(f"resumed at {st.current_state.value}")
        if st.current_state == S.AWAITING_CLARIFICATION:
            open_q = [q for q in st.clarifications if q.id in st.mode.get("open_questions", [])]
            if open_q and all(q.answer for q in open_q):
                self.transition(S.REVISE_SPEC, "clarifications answered")
            else:
                return st.current_state
        self.store.save_state(st)
        while st.current_state not in FINAL_STATES and st.current_state not in PAUSED:
            handler = self.handlers[st.current_state]
            try:
                nxt = await handler()
            except asyncio.CancelledError:
                self.transition(S.CANCELLED, "interrupted (resumable with `ava resume`)")
                raise
            except BudgetExceeded as e:
                st.final_message = f"budget exhausted: {e}"
                self.transition(S.BUDGET_EXHAUSTED, str(e))
                break
            except (FatalRunError, DockerUnavailable, ConfigError, NoPrice) as e:
                st.final_message = str(e)
                self.transition(S.FAILED, str(e))
                break
            self.transition(nxt)
            _maybe_crash(nxt)
        if st.current_state in FINAL_STATES and not st.final_message:
            st.final_message = self.stages_summary()
            self.store.save_state(st)
        return st.current_state

    def stages_summary(self) -> str:
        st = self.state
        ev = self.stages.best_eval()
        if ev is None:
            return f"ended in {st.current_state.value}"
        return (f"best {st.best_candidate_id} passes {len(ev.passed)}/{len(ev.passed) + len(ev.failed) + len(ev.missing)} "
                f"available mandatory tests (spec v{ev.spec_version}, suite v{ev.suite_version})")


def _maybe_crash(state: S) -> None:
    """Failure injection for tests: AVA_TEST_CRASH_AFTER=<STATE> hard-kills the process after saving it."""
    if os.environ.get("AVA_TEST_CRASH_AFTER") == state.value:
        os._exit(137)
