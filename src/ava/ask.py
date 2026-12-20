"""Multi-model answers (``ava ask``): independent answers, cross-model critique, self-revision, synthesis.

For requests that cannot be checked by running code (explanations, designs, reviews, plans, code meant to be applied
by the caller). The same rules as competitions, where they carry over:

* Independence: each model answers the request on its own, without seeing the others.
* Anonymity: critics see the other answers as "Response A", "Response B", ... and never their authors.
* Ownership: each model revises only its own answer, replying to every critique against it (accepted, partly
  accepted or rejected, with a reason).
* Equal opportunity: the same prompts and the same output limit for every model; a round happens for everyone or
  for no one (checked against the budget before it starts); a failed call loses that turn, nobody gets an extra one.
* Synthesis by an independent judge (the adjudicator role, normally a different provider): it sees the final
  anonymous answers, the critiques and the replies, and writes the final answer with the points of agreement and
  the disagreements it had to resolve. It is a judgement, not a verification: nothing here was executed.

Everything is recorded in the run folder: ``ask.json`` (state and progress, rewritten after every phase),
``prompts/`` (every call), ``answer.md`` (the result).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel

from ava.budget import Budget, BudgetExceeded, call_cost
from ava.config import AppConfig
from ava.llm import LLM
from ava.models import BudgetState
from ava.providers.base import Provider
from ava.stages import gather
from ava.store import RunStore, atomic_write

MAX_REQUEST_CHARS = 20_000
MAX_CONTEXT_CHARS = 120_000
MAX_ROUNDS = 3
JUDGE = "adjudicator"
FINAL = ("done", "done_with_failures", "failed", "cancelled", "budget_stopped")


class AskError(Exception):
    """The request cannot be run (empty, too long, too expensive for the budget...)."""


# --------------------------------------------------------------------------- schemas


class AnswerOut(BaseModel):
    answer: str
    key_points: list[str]
    assumptions: list[str]
    confidence: Literal["low", "medium", "high"]


class Critique(BaseModel):
    target: str
    severity: Literal["critical", "major", "minor"]
    issue: str
    evidence: str
    suggestion: str


class CritiqueOut(BaseModel):
    critiques: list[Critique]


class Reply(BaseModel):
    critique_id: str
    decision: Literal["accepted", "partly_accepted", "rejected"]
    reason: str


class ReviseOut(BaseModel):
    changed: bool
    answer: str
    replies: list[Reply]


class Disagreement(BaseModel):
    topic: str
    positions: list[str]
    resolution: str


class SynthesisOut(BaseModel):
    final_answer: str
    agreement: list[str]
    disagreements: list[Disagreement]
    upheld_critiques: list[str]
    dismissed_critiques: list[str]
    caveats: list[str]
    confidence: Literal["low", "medium", "high"]


# --------------------------------------------------------------------------- prompts

PEER_SYSTEM = (
    "You are one of several independent expert models answering the same software-development request. Other "
    "models answer it too; afterwards the answers are compared, criticised and judged. Be correct and specific "
    "rather than long. Say what you assume. When you are unsure, say so instead of guessing. If the request asks "
    "for code, give complete code for the parts that change, in fenced code blocks with the file path above each.")
CRITIC_SYSTEM = (
    "You review other models' answers to a software-development request. Find what is actually wrong or missing: "
    "incorrect claims, bugs, unhandled cases, security problems, misread requirements, unjustified assumptions. "
    "Each critique must be concrete and checkable (quote or point to the part, explain why it is wrong, and say "
    "what would fix it). Do not criticise style or length unless it changes correctness. Do not invent problems: "
    "an empty list is a valid review of an answer you find correct.")
REVISER_SYSTEM = (
    "You wrote one of several answers to a software-development request. Other models have criticised it. Decide "
    "on EVERY critique: accept it, partly accept it or reject it, with a reason. Reject a critique that is wrong, "
    "and say why; do not give in to a critique only because it was made. Then give your complete revised answer "
    "(or your original one, with changed=false, if no critique holds).")
JUDGE_SYSTEM = (
    "You are an independent judge. Several models answered the same software-development request, criticised "
    "each other's answers and revised their own. Write the best final answer to the request. Use what holds up; "
    "where the answers disagree, decide on the merits and say how you resolved it. Do not average opinions or "
    "prefer the majority: one correct answer beats several wrong ones. Uphold a critique only if it is right. "
    "Say plainly what remains uncertain. Nothing here was executed or tested.")


def _request_block(request: str, context: str) -> str:
    out = f"## Request\n<<<\n{request}\n>>>"
    if context:
        out += f"\n\n## Context supplied with the request (files, code, notes)\n<<<\n{context}\n>>>"
    return out


def answer_prompt(request: str, context: str) -> str:
    return _request_block(request, context) + "\n\nAnswer the request."


def critique_prompt(request: str, context: str, others: dict[str, str]) -> str:
    shown = "\n\n".join(f"### {label}\n{text}" for label, text in others.items())
    return (_request_block(request, context) + f"\n\n## Answers by other models\n{shown}\n\n"
            "Critique these answers. For each problem give: target (exactly one of "
            f"{', '.join(repr(k) for k in others)}), severity (critical: wrong or harmful result; major: a real "
            "defect or omission; minor: a small inaccuracy), issue, evidence (the part of the answer and why it is "
            "wrong), suggestion.")


def revise_prompt(request: str, context: str, own: str, critiques: list[dict[str, Any]]) -> str:
    shown = "\n".join(f"- [{c['id']}] ({c['severity']}) {c['issue']} | evidence: {c['evidence']} | suggestion: "
                      f"{c['suggestion']}" for c in critiques)
    return (_request_block(request, context) + f"\n\n## Your current answer\n{own}\n\n## Critiques of your "
            f"answer\n{shown}\n\nReply to every critique by its id, then give your complete revised answer.")


def synthesis_prompt(request: str, context: str, answers: dict[str, str], critiques: list[dict[str, Any]]) -> str:
    shown = "\n\n".join(f"### {label}\n{text}" for label, text in answers.items())
    crit = "\n".join(
        f"- [{c['id']}] against {c['target_label']} ({c['severity']}): {c['issue']} | evidence: {c['evidence']}"
        + (f" | author's reply: {c['reply']['decision']}: {c['reply']['reason']}" if c.get("reply") else
           " | no reply") for c in critiques) or "(no critiques)"
    return (_request_block(request, context) + f"\n\n## Final answers (after revision)\n{shown}\n\n## Critiques "
            f"and the authors' replies\n{crit}\n\nWrite the final answer. List the points the answers agree on, the "
            "disagreements and how you resolved each, the critique ids you uphold and those you dismiss, and the "
            "caveats that remain.")


# --------------------------------------------------------------------------- run


def labels(n: int) -> list[str]:
    return [f"Response {chr(ord('A') + i)}" for i in range(n)]


def new_ask_state(run_id: str, request: str, context: str, cfg: AppConfig, agents: list[str], rounds: int,
                  extra: dict[str, Any]) -> dict[str, Any]:
    request, context = request.strip(), (context or "").strip()
    if not request:
        raise AskError("the request is empty")
    if len(request) > MAX_REQUEST_CHARS:
        raise AskError(f"the request is longer than {MAX_REQUEST_CHARS} characters")
    if len(context) > MAX_CONTEXT_CHARS:
        raise AskError(f"the context is longer than {MAX_CONTEXT_CHARS} characters; send only the relevant parts")
    if len(agents) < 2:
        raise AskError("a multi-model answer needs at least 2 models")
    if not 0 <= rounds <= MAX_ROUNDS:
        raise AskError(f"critique rounds must be between 0 and {MAX_ROUNDS}")
    max_tokens = min(cfg.role(a).max_tokens for a in agents)  # equal output limit for every model
    return {
        "workflow": "ask", "run_id": run_id, "status": "running", "phase": "starting", "request": request,
        "context": context, "agents": list(agents), "rounds": rounds, "max_tokens": max_tokens,
        "models": {a: f"{cfg.role(a).provider}:{cfg.role(a).model}" for a in [*agents, JUDGE]},
        "answers": {}, "history": [], "critiques": [], "synthesis": None, "incomplete": [], "stop": None,
        "progress": [], "started": time.time(), "budget": BudgetState(
            max_cost_usd=cfg.max_cost_usd, max_total_tokens=cfg.max_total_tokens).model_dump(), **extra}


def worst_case_usd(cfg: AppConfig, agents: list[str], rounds: int, request: str, context: str) -> float:
    """The most the whole run can cost if every call uses its full output limit (no retries)."""
    max_tokens = min(cfg.role(a).max_tokens for a in agents)
    base = (len(request) + len(context)) // 3 + 1500
    n = len(agents)
    total = 0.0
    for a in agents:
        price = cfg.price(cfg.role(a).model)
        if price is None:
            raise AskError(f"model '{cfg.role(a).model}' has no price entry; real calls refused")
        total += call_cost(price, base, max_tokens)  # answer
        total += rounds * call_cost(price, base + (n - 1) * max_tokens, max_tokens)  # critique
        total += rounds * call_cost(price, base + 2 * max_tokens, max_tokens)  # revise
    judge = cfg.role(JUDGE)
    jprice = cfg.price(judge.model)
    if jprice is None:
        raise AskError(f"model '{judge.model}' has no price entry; real calls refused")
    total += call_cost(jprice, base + (n + 1) * max_tokens, judge.max_tokens)
    return total


class AskRun:
    """Drives one multi-model answer. ``save`` is called after every phase (progress for the MCP server)."""

    def __init__(self, state: dict[str, Any], store: RunStore, cfg: AppConfig, providers: dict[str, Provider],
                 log: Any = None) -> None:
        self.s, self.store, self.cfg = state, store, cfg
        self.budget_state = BudgetState.model_validate(state["budget"])
        self.budget = Budget(self.budget_state, cfg.prices)
        self.counter = len(list((store.root / "prompts").glob("*.json"))) if (store.root / "prompts").is_dir() else 0
        self.llm = LLM(cfg, self.budget, providers, record=self._record, concurrency=cfg.concurrency)
        self.log = log or (lambda msg: None)

    def _record(self, stage: str, agent: str, data: dict[str, Any]) -> None:
        self.counter += 1
        self.store.save_prompt(self.counter, stage, agent, data)

    def save(self) -> None:
        self.s["budget"] = self.budget_state.model_dump()
        atomic_write(self.store.root / "ask.json", json.dumps(self.s, indent=1))

    def progress(self, msg: str) -> None:
        self.s["progress"].append({"t": round(time.time() - self.s["started"], 1), "msg": msg})
        self.log(msg)
        self.save()

    def current(self, agent: str) -> Optional[str]:
        versions = self.s["answers"].get(agent)
        return versions[-1]["answer"] if versions else None

    def live(self) -> list[str]:
        return [a for a in self.s["agents"] if self.current(a) is not None]

    def _affords(self, calls: list[tuple[str, str, str]], model: type[BaseModel], max_tokens: int) -> bool:
        """Can the run reserve ALL these calls at once? A phase runs for every model or for none."""
        need = sum(self.llm.worst_case_usd(role, system, user, model, max_tokens) for role, system, user in calls)
        return need <= self.budget.remaining_usd() + 1e-12

    async def run(self) -> str:
        s = self.s
        try:
            if not s["answers"]:
                await self.answer_phase()
            done_rounds = len([h for h in s["history"] if h["phase"] == "revise"])
            for r in range(done_rounds + 1, s["rounds"] + 1):
                if len(self.live()) < 2:
                    break
                if not await self.critique_phase(r) or not await self.revise_phase(r):
                    break
            if s["synthesis"] is None and self.live():
                await self.synthesis_phase()
        except BudgetExceeded as e:
            s["stop"] = f"budget: {e}"
            s["incomplete"].append(f"stopped by the budget: {e}")
        except AskError as e:
            s["stop"] = f"failed: {e}"
            s["incomplete"].append(str(e))
        return self.finish()

    async def answer_phase(self) -> None:
        s = self.s
        s["phase"] = "answering"
        self.progress(f"{len(s['agents'])} models answering independently")
        users = {a: answer_prompt(s["request"], s["context"]) for a in s["agents"]}
        if not self._affords([(a, PEER_SYSTEM, u) for a, u in users.items()], AnswerOut, s["max_tokens"]):
            raise AskError("the budget cannot pay for one answer from every model; raise it")
        results = await gather(*(self.llm.call(a, "ask_answer", PEER_SYSTEM, users[a], AnswerOut,
                                               max_tokens=s["max_tokens"]) for a in s["agents"]))
        for a, (out, usage) in zip(s["agents"], results, strict=True):
            if out is None:
                s["incomplete"].append(f"{a}'s answer call failed: {usage.failure[:200]}")
                continue
            s["answers"][a] = [{"round": 0, "answer": out.answer, "key_points": out.key_points,
                                "assumptions": out.assumptions, "confidence": out.confidence}]
        s["history"].append({"phase": "answer", "round": 0, "ok": sorted(s["answers"])})
        self.progress(f"{len(s['answers'])} of {len(s['agents'])} models answered")
        if not s["answers"]:
            raise AskError("no model produced an answer: " + "; ".join(s["incomplete"]))

    async def critique_phase(self, r: int) -> bool:
        s, live = self.s, self.live()
        s["phase"] = f"critique round {r}"
        jobs, meta = [], []
        for critic in live:
            others = [a for a in live if a != critic]
            mapping = dict(zip(labels(len(others)), others, strict=True))
            user = critique_prompt(s["request"], s["context"], {lbl: self.current(a) or "" for lbl, a in
                                                                mapping.items()})
            jobs.append((critic, user))
            meta.append((critic, mapping))
        if not self._affords([(c, CRITIC_SYSTEM, u) for c, u in jobs], CritiqueOut, s["max_tokens"]):
            s["stop"] = f"budget: round {r} critiques cannot be paid for every model"
            self.progress(f"round {r}: not enough budget for every model to critique; going to synthesis")
            return False
        self.progress(f"round {r}: {len(live)} models critiquing each other anonymously")
        results = await gather(*(self.llm.call(c, "ask_critique", CRITIC_SYSTEM, u, CritiqueOut,
                                               meta={"iteration": r}, max_tokens=s["max_tokens"]) for c, u in jobs))
        count = 0
        for (critic, mapping), (out, usage) in zip(meta, results, strict=True):
            if out is None:
                s["incomplete"].append(f"round {r}: {critic}'s critique call failed: {usage.failure[:200]}")
                continue
            for c in out.critiques:
                target = mapping.get(c.target.strip())
                if target is None:
                    continue  # a critique of an answer that was not shown cannot be attributed
                count += 1
                s["critiques"].append({"id": f"r{r}c{len(s['critiques']) + 1}", "round": r, "by": critic,
                                       "target": target, "severity": c.severity, "issue": c.issue,
                                       "evidence": c.evidence, "suggestion": c.suggestion, "reply": None})
        s["history"].append({"phase": "critique", "round": r, "critiques": count})
        self.progress(f"round {r}: {count} critique(s)")
        return True

    async def revise_phase(self, r: int) -> bool:
        s = self.s
        s["phase"] = f"revise round {r}"
        todo = []
        for a in self.live():
            mine = [c for c in s["critiques"] if c["round"] == r and c["target"] == a]
            if mine:
                todo.append((a, mine, revise_prompt(s["request"], s["context"], self.current(a) or "", mine)))
        if not todo:
            s["history"].append({"phase": "revise", "round": r, "revised": [], "note": "no critiques to answer"})
            if r < s["rounds"]:
                s["stop"] = f"no critiques in round {r}: nothing left to dispute"
            self.progress(f"round {r}: no critiques, nothing to revise")
            return False  # further rounds would review the same unchanged answers
        if not self._affords([(a, REVISER_SYSTEM, u) for a, _m, u in todo], ReviseOut, s["max_tokens"]):
            s["stop"] = f"budget: round {r} revisions cannot be paid for every criticised model"
            self.progress(f"round {r}: not enough budget for every criticised model to revise; going to synthesis")
            return False
        self.progress(f"round {r}: {len(todo)} model(s) replying to critiques and revising")
        results = await gather(*(self.llm.call(a, "ask_revise", REVISER_SYSTEM, u, ReviseOut,
                                               meta={"iteration": r}, max_tokens=s["max_tokens"])
                                 for a, _m, u in todo))
        revised = []
        for (a, mine, _u), (out, usage) in zip(todo, results, strict=True):
            if out is None:
                s["incomplete"].append(f"round {r}: {a}'s revision call failed (its answer is unchanged): "
                                       f"{usage.failure[:200]}")
                continue
            by_id = {rep.critique_id.strip(): rep for rep in out.replies}
            for c in mine:
                rep = by_id.get(c["id"])
                c["reply"] = ({"decision": rep.decision, "reason": rep.reason} if rep else
                              {"decision": "no reply", "reason": "the author did not reply to this critique"})
            if out.changed and out.answer.strip() and out.answer.strip() != (self.current(a) or "").strip():
                prev = s["answers"][a][-1]
                s["answers"][a].append({**prev, "round": r, "answer": out.answer})
                revised.append(a)
        s["history"].append({"phase": "revise", "round": r, "revised": revised})
        self.progress(f"round {r}: {len(revised)} answer(s) revised")
        return True

    async def synthesis_phase(self) -> None:
        s = self.s
        s["phase"] = "synthesizing"
        live = self.live()
        mapping = dict(zip(labels(len(live)), live, strict=True))
        back = {a: lbl for lbl, a in mapping.items()}
        crit = [{**c, "target_label": back.get(c["target"], "?")} for c in s["critiques"] if c["target"] in back]
        user = synthesis_prompt(s["request"], s["context"], {lbl: self.current(a) or "" for lbl, a in
                                                             mapping.items()}, crit)
        judge = self.cfg.role(JUDGE)
        if not self._affords([(JUDGE, JUDGE_SYSTEM, user)], SynthesisOut, judge.max_tokens):
            s["incomplete"].append("the budget cannot pay for the synthesis; the answers are returned unjudged")
            return
        self.progress(f"synthesizing {len(live)} answer(s) with the independent judge ({s['models'][JUDGE]})")
        out, usage = await self.llm.call(JUDGE, "ask_synthesize", JUDGE_SYSTEM, user, SynthesisOut)
        if out is None:
            s["incomplete"].append(f"synthesis call failed: {usage.failure[:200]}")
            return
        s["synthesis"] = {**out.model_dump(), "labels": mapping}

    def finish(self) -> str:
        s = self.s
        if s["synthesis"] is not None:
            status = "done_with_failures" if s["incomplete"] else "done"
        elif self.live():
            status = "budget_stopped" if (s["stop"] or "").startswith("budget") else "done_with_failures"
        else:
            status = "failed"
        s["status"], s["phase"] = status, "finished"
        s["finished"] = time.time()
        self.save()  # copies the judge's cost into the state, which the report reads
        atomic_write(self.store.root / "answer.md", answer_markdown(s))
        self.progress(f"finished: {status}")
        return status


def answer_markdown(s: dict[str, Any]) -> str:
    """The result: final answer first, then how it was reached."""
    b = BudgetState.model_validate(s["budget"])
    out = []
    syn = s.get("synthesis")
    if syn:
        out += ["# Final answer", "", syn["final_answer"].strip(), ""]
    else:
        out += ["# No synthesized answer", "", "The judge did not produce a final answer "
                f"({'; '.join(s['incomplete']) or s.get('stop') or 'not reached'}). The models' latest answers "
                "follow.", ""]
        for a in [x for x in s["agents"] if s["answers"].get(x)]:
            out += [f"## {a} ({s['models'][a]})", "", s["answers"][a][-1]["answer"].strip(), ""]
    out += ["---", "", "## How this answer was reached", "",
            f"- Models: {', '.join(f'{a} ({s['models'][a]})' for a in s['agents'])}; judge: {s['models'][JUDGE]}",
            f"- Critique rounds: {len([h for h in s['history'] if h['phase'] == 'critique'])} of {s['rounds']}; "
            f"critiques: {len(s['critiques'])}"]
    for a in s["agents"]:
        versions = s["answers"].get(a, [])
        against = [c for c in s["critiques"] if c["target"] == a]
        accepted = sum(1 for c in against if c["reply"] and c["reply"]["decision"] != "rejected"
                       and c["reply"]["decision"] != "no reply")
        out.append(f"- {a}: {'no answer' if not versions else f'{len(versions) - 1} revision(s)'}; criticised "
                   f"{len(against)} time(s), accepted or partly accepted {accepted}")
    if syn:
        names = syn.get("labels", {})
        out += ["", f"Judge's confidence: **{syn['confidence']}**"]
        if syn["agreement"]:
            out += ["", "Agreed by the answers:", *[f"- {x}" for x in syn["agreement"]]]
        if syn["disagreements"]:
            out += ["", "Disagreements and how they were resolved:"]
            for d in syn["disagreements"]:
                out.append(f"- **{d['topic']}**: {' / '.join(d['positions'])} → {d['resolution']}")
        if syn["caveats"]:
            out += ["", "Caveats:", *[f"- {x}" for x in syn["caveats"]]]
        out += ["", "Upheld critiques: " + (", ".join(syn["upheld_critiques"]) or "none")
                + "; dismissed: " + (", ".join(syn["dismissed_critiques"]) or "none"),
                "Answer labels seen by the judge: " + ", ".join(f"{k} = {v}" for k, v in names.items())]
    if s["critiques"]:
        out += ["", "### Critiques", ""]
        for c in s["critiques"]:
            rep = c["reply"] or {"decision": "not answered", "reason": ""}
            out.append(f"- [{c['id']}] {c['by']} → {c['target']} ({c['severity']}): {c['issue']} — reply: "
                       f"{rep['decision']}" + (f" ({rep['reason']})" if rep["reason"] else ""))
    if s["incomplete"]:
        out += ["", "**Incomplete:** " + "; ".join(s["incomplete"])]
    out += ["", f"Cost: ${b.usage_reported_usd:.4f} model cost, estimated bill ${b.billed_usd:.4f} (budget "
                f"${b.max_cost_usd:.2f}); {b.tokens_in} in / {b.tokens_out} out tokens.",
            "Nothing in this answer was executed or tested: it is the models' judgement, cross-examined.", ""]
    return "\n".join(out)


def load_ask(root: Path) -> dict[str, Any]:
    return json.loads((Path(root) / "ask.json").read_text())
