"""Deterministic mock provider: replies come from fixture JSON under ``examples/<task>/mock/``.

Only the network call is replaced. Replies are returned as TEXT and go through exactly the same
parsing, validation, retry and budget code as real replies.

Fixture lookup for a call (stage S, agent A): ``S__A.json`` then ``S.json``. Formats:

* ``{"response": obj}``                    - always this reply
* ``{"responses": [obj | "raw text", ...]}`` - nth call gets nth reply (last one repeats)
* ``{"by_spec_version": {"1": fixture, "2": fixture, "default": fixture}}``
* ``{"by_iteration": {"0": fixture, ...}}``  - keyed on meta["iteration"]
* ``{"rules": [{"match": {...}, "reply": {...}}], "default": {...}, "list_key": "verdicts",
  "label_key": "test_label"}`` - per-item stages: one reply per ``meta["items"]`` entry, the first
  rule whose ``match`` is a subset of the item wins.
* any object may use ``"code_file": "x.py"`` which is replaced by ``"code": <file contents>``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ava.providers.base import Capabilities, LLMRequest, LLMResponse, ProviderError


class MockProvider:
    name = "mock"

    def __init__(self, fixtures_dir: Path, latency_s: float = 0.0) -> None:
        self.dir = Path(fixtures_dir)
        self.latency_s = latency_s
        self.calls: dict[str, int] = {}
        self.requests: list[LLMRequest] = []

    def capabilities(self, model: str, overrides: dict[str, Any]) -> Capabilities:
        return Capabilities(supports_temperature=False, supports_effort=False, structured_output="prompt")

    async def complete(self, req: LLMRequest, caps: Capabilities | None = None) -> LLMResponse:
        self.requests.append(req)
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        stage, agent = req.meta.get("stage", "?"), req.meta.get("agent", "?")
        if stage == "validate":
            text = "{}"
        else:
            fixture = self._load(stage, agent)
            key = f"{stage}__{agent}"
            n = self.calls.get(key, 0)
            self.calls[key] = n + 1
            reply = self._resolve(fixture, req.meta, n)
            text = reply if isinstance(reply, str) else json.dumps(reply)
        tokens_in = (len(req.system) + len(req.user)) // 4 + 1
        return LLMResponse(text=text, tokens_in=tokens_in, tokens_out=len(text) // 4 + 1,
                           latency_ms=self.latency_s * 1000, model=req.model, stop_reason="end_turn")

    # ------------------------------------------------------------------ fixture resolution
    def _load(self, stage: str, agent: str) -> Any:
        for name in (f"{stage}__{agent}.json", f"{stage}.json"):
            p = self.dir / name
            if p.is_file():
                return json.loads(p.read_text())
        raise ProviderError(f"mock: no fixture for stage={stage} agent={agent} in {self.dir}")

    def _resolve(self, fx: Any, meta: dict[str, Any], n: int) -> Any:
        if isinstance(fx, dict) and "by_spec_version" in fx:
            table = fx["by_spec_version"]
            return self._resolve(table.get(str(meta.get("spec_version", 1)), table.get("default")), meta, n)
        if isinstance(fx, dict) and "by_iteration" in fx:
            table = fx["by_iteration"]
            return self._resolve(table.get(str(meta.get("iteration", 0)), table.get("default")), meta, n)
        if fx is None:
            raise ProviderError("mock: fixture has no entry for this spec version / iteration")
        if isinstance(fx, dict) and "responses" in fx:
            seq = fx["responses"]
            return self._expand(seq[min(n, len(seq) - 1)])
        if isinstance(fx, dict) and "response" in fx:
            return self._expand(fx["response"])
        if isinstance(fx, dict) and "rules" in fx:
            return self._per_item(fx, meta.get("items", []))
        return self._expand(fx)

    def _per_item(self, fx: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
        list_key, label_key = fx.get("list_key", "verdicts"), fx.get("label_key", "test_label")
        out = []
        for item in items:
            reply = next((r["reply"] for r in fx["rules"] if _matches(r.get("match", {}), item)), fx.get("default"))
            if reply is None:
                continue
            out.append({label_key: item["label"], **self._expand(reply)})
        return {list_key: out}

    def _expand(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            obj = {k: self._expand(v) for k, v in obj.items()}
            if "code_file" in obj:
                obj["code"] = (self.dir / obj.pop("code_file")).read_text()
            return obj
        if isinstance(obj, list):
            return [self._expand(v) for v in obj]
        return obj


def _matches(pattern: dict[str, Any], item: dict[str, Any]) -> bool:
    for key, want in pattern.items():
        have = item.get(key)
        if isinstance(want, dict) and isinstance(have, dict):
            if not _matches(want, have):
                return False
        elif have != want:
            return False
    return True
