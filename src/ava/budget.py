"""Budget: reserve before dispatch, settle with usage-reported cost, enforce limits.

Two figures are tracked everywhere: "estimated/reserved" and "usage-reported" (API token counts x
price table). Neither is "confirmed": the real bill may differ.

Model cost vs bill: ``usage_reported_usd`` is the model cost at list price for every call, free or not; it is what
the run budget, the equal shares and benchmark comparisons use. ``billed_usd`` is the estimated money actually
charged: the same figures for paid providers, $0 for providers marked ``free_tier``.

Failures are part of the bill. A call that returned usage but no usable result (truncated, invalid JSON) is settled
like any other call and counted in ``failed_calls``. Provider retries are counted with the time spent waiting. An
attempt that failed after the request may already have been processed (connection lost, server error, unreadable
reply) has unknown billing: it is charged at its worst case to ``unconfirmed_usd``, which counts against the limits.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Optional

from ava.config import Price
from ava.models import BudgetState, StageCost
from ava.providers.base import Attempt


class BudgetExceeded(Exception):
    """The next call (or stage) does not fit in the remaining budget."""


class NoPrice(Exception):
    """A model without a price entry cannot be used for real calls."""


@dataclass
class Reservation:
    model: str
    stage: str
    agent: str
    cost_usd: float
    tokens: int
    open: bool = True
    billed: bool = True  # False: a free-tier provider (no money charged)


def call_cost(price: Price, tokens_in: int, tokens_out: int) -> float:
    return tokens_in * price.input_per_mtok / 1e6 + tokens_out * price.output_per_mtok / 1e6


class Budget:
    """Thread-safe reservation ledger over a persisted ``BudgetState``."""

    def __init__(self, state: BudgetState, prices: dict[str, Price]) -> None:
        self.state = state
        self.prices = prices
        self._lock = threading.Lock()
        self._agent_open: dict[str, float] = {}  # outstanding reservations per agent (competition caps)

    def price(self, model: str) -> Price:
        p = self.prices.get(model)
        if p is None:
            raise NoPrice(f"model '{model}' has no price entry; refusing to call it")
        return p

    def committed_usd(self) -> float:
        return self.state.usage_reported_usd + self.state.unconfirmed_usd + self.state.reserved_usd

    def remaining_usd(self) -> float:
        return self.state.max_cost_usd - self.committed_usd()

    def agent_committed_usd(self, agent: str) -> float:
        bucket = self.state.per_agent.get(agent)
        spent = (bucket.usage_reported_usd + bucket.unconfirmed_usd) if bucket else 0.0
        return spent + self._agent_open.get(agent, 0.0)

    def agent_remaining_usd(self, agent: str) -> Optional[float]:
        """Remaining equal share of a competitor, or None when the agent has no cap."""
        cap = self.state.agent_caps_usd.get(agent)
        return None if cap is None else cap - self.agent_committed_usd(agent)

    def fits(self, model: str, est_in: int, max_tokens: int) -> bool:
        cost = call_cost(self.price(model), est_in, max_tokens)
        used_tokens = self.state.tokens_in + self.state.tokens_out + self.state.reserved_tokens
        return (self.committed_usd() + cost <= self.state.max_cost_usd + 1e-12
                and used_tokens + est_in + max_tokens <= self.state.max_total_tokens)

    def reserve(self, model: str, est_in: int, max_tokens: int, stage: str, agent: str,
                billed: bool = True) -> Reservation:
        """Reserve worst-case cost (max_tokens x output price + estimated input). Atomic."""
        price = self.price(model)
        cost = call_cost(price, est_in, max_tokens)
        tokens = est_in + max_tokens
        with self._lock:
            used_tokens = self.state.tokens_in + self.state.tokens_out + self.state.reserved_tokens
            if self.committed_usd() + cost > self.state.max_cost_usd + 1e-12:
                raise BudgetExceeded(
                    f"{stage}/{agent}: reservation ${cost:.4f} exceeds remaining ${self.remaining_usd():.4f}")
            if used_tokens + tokens > self.state.max_total_tokens:
                raise BudgetExceeded(f"{stage}/{agent}: reservation of {tokens} tokens exceeds token budget")
            cap = self.state.agent_caps_usd.get(agent)
            if cap is not None and self.agent_committed_usd(agent) + cost > cap + 1e-12:
                raise BudgetExceeded(f"{stage}/{agent}: reservation ${cost:.4f} exceeds the agent's equal share "
                                     f"(${cap:.4f}, committed ${self.agent_committed_usd(agent):.4f})")
            self._agent_open[agent] = self._agent_open.get(agent, 0.0) + cost
            self.state.reserved_usd += cost
            self.state.reserved_tokens += tokens
            self.state.total_reserved_usd += cost
            for bucket in self._buckets(stage, agent):
                bucket.reserved_usd += cost
            return Reservation(model, stage, agent, cost, tokens, billed=billed)

    def settle(self, res: Reservation, tokens_in: int, tokens_out: int, latency_ms: float,
               reasoning_tokens: int = 0) -> float:
        """Release the reservation and record usage-reported cost. Returns that cost."""
        cost = call_cost(self.price(res.model), tokens_in, tokens_out)
        with self._lock:
            self._release_locked(res)
            self.state.usage_reported_usd += cost
            if res.billed:
                self.state.billed_usd += cost
            self.state.tokens_in += tokens_in
            self.state.tokens_out += tokens_out
            for bucket in self._buckets(res.stage, res.agent):
                bucket.usage_reported_usd += cost
                if res.billed:
                    bucket.billed_usd += cost
                bucket.tokens_in += tokens_in
                bucket.tokens_out += tokens_out
                bucket.latency_ms += latency_ms
                bucket.calls += 1
                bucket.reasoning_tokens += reasoning_tokens
        return cost

    def record_attempts(self, res: Reservation, attempts: list[Attempt], retries: int) -> float:
        """Account for provider-level failed attempts of one call: ``retries`` attempts were retried, the wait
        time is added up, and every attempt with unknown billing is charged at the reservation's worst case.
        Returns the unconfirmed charge."""
        unknown = sum(1 for a in attempts if a.billed_unknown) * res.cost_usd
        with self._lock:
            self.state.unconfirmed_usd += unknown
            if res.billed:
                self.state.billed_usd += unknown
            for bucket in self._buckets(res.stage, res.agent):
                bucket.retries += retries
                bucket.retry_wait_s += sum(a.wait_s for a in attempts)
                bucket.unconfirmed_usd += unknown
                if res.billed:
                    bucket.billed_usd += unknown
        return unknown

    def record_failed_call(self, stage: str, agent: str) -> None:
        """A call that produced no usable result (its cost, if any, is settled separately)."""
        with self._lock:
            for bucket in self._buckets(stage, agent):
                bucket.failed_calls += 1

    def release(self, res: Reservation) -> None:
        """Release without usage (call failed before the API reported usage)."""
        with self._lock:
            self._release_locked(res)

    def _release_locked(self, res: Reservation) -> None:
        if res.open:
            self._agent_open[res.agent] = max(0.0, self._agent_open.get(res.agent, 0.0) - res.cost_usd)
            self.state.reserved_usd = max(0.0, self.state.reserved_usd - res.cost_usd)
            self.state.reserved_tokens = max(0, self.state.reserved_tokens - res.tokens)
            res.open = False

    def _buckets(self, stage: str, agent: str) -> list[StageCost]:
        return [self.state.per_stage.setdefault(stage, StageCost()),
                self.state.per_agent.setdefault(agent, StageCost())]
