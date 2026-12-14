"""Budget: reserve before dispatch, settle with usage-reported cost, enforce limits.

Two figures are tracked everywhere: "estimated/reserved" and "usage-reported" (API token counts x
price table). Neither is "confirmed": the real bill may differ.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from ava.config import Price
from ava.models import BudgetState, StageCost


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


def call_cost(price: Price, tokens_in: int, tokens_out: int) -> float:
    return tokens_in * price.input_per_mtok / 1e6 + tokens_out * price.output_per_mtok / 1e6


class Budget:
    """Thread-safe reservation ledger over a persisted ``BudgetState``."""

    def __init__(self, state: BudgetState, prices: dict[str, Price]) -> None:
        self.state = state
        self.prices = prices
        self._lock = threading.Lock()

    def price(self, model: str) -> Price:
        p = self.prices.get(model)
        if p is None:
            raise NoPrice(f"model '{model}' has no price entry; refusing to call it")
        return p

    def committed_usd(self) -> float:
        return self.state.usage_reported_usd + self.state.reserved_usd

    def remaining_usd(self) -> float:
        return self.state.max_cost_usd - self.committed_usd()

    def fits(self, model: str, est_in: int, max_tokens: int) -> bool:
        cost = call_cost(self.price(model), est_in, max_tokens)
        used_tokens = self.state.tokens_in + self.state.tokens_out + self.state.reserved_tokens
        return (self.committed_usd() + cost <= self.state.max_cost_usd + 1e-12
                and used_tokens + est_in + max_tokens <= self.state.max_total_tokens)

    def reserve(self, model: str, est_in: int, max_tokens: int, stage: str, agent: str) -> Reservation:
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
            self.state.reserved_usd += cost
            self.state.reserved_tokens += tokens
            self.state.total_reserved_usd += cost
            for bucket in self._buckets(stage, agent):
                bucket.reserved_usd += cost
            return Reservation(model, stage, agent, cost, tokens)

    def settle(self, res: Reservation, tokens_in: int, tokens_out: int, latency_ms: float) -> float:
        """Release the reservation and record usage-reported cost. Returns that cost."""
        cost = call_cost(self.price(res.model), tokens_in, tokens_out)
        with self._lock:
            self._release_locked(res)
            self.state.usage_reported_usd += cost
            self.state.tokens_in += tokens_in
            self.state.tokens_out += tokens_out
            for bucket in self._buckets(res.stage, res.agent):
                bucket.usage_reported_usd += cost
                bucket.tokens_in += tokens_in
                bucket.tokens_out += tokens_out
                bucket.latency_ms += latency_ms
                bucket.calls += 1
        return cost

    def release(self, res: Reservation) -> None:
        """Release without usage (call failed before the API reported usage)."""
        with self._lock:
            self._release_locked(res)

    def _release_locked(self, res: Reservation) -> None:
        if res.open:
            self.state.reserved_usd = max(0.0, self.state.reserved_usd - res.cost_usd)
            self.state.reserved_tokens = max(0, self.state.reserved_tokens - res.tokens)
            res.open = False

    def _buckets(self, stage: str, agent: str) -> list[StageCost]:
        return [self.state.per_stage.setdefault(stage, StageCost()),
                self.state.per_agent.setdefault(agent, StageCost())]
