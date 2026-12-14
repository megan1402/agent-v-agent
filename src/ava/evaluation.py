"""Pure functions over tests and results: dedup, clustering, evaluation, ranking, regressions, scores.

No I/O and no LLM calls. Cluster counts are a heuristic and are never "unique bugs".
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable, Optional

from ava.models import (Candidate, Evaluation, ExecResult, ExecStatus, RankingKey, TestCase, TestStatus, TestSuite,
                        Trust)

ResultIndex = dict[tuple[str, str], ExecResult]


def dedup(existing: list[TestCase], new: Iterable[TestCase]) -> list[TestCase]:
    """Return tests from ``new`` not already present. Duplicates add their author as co-discoverer."""
    by_id = {t.id: t for t in existing}
    added: list[TestCase] = []
    for t in new:
        prev = by_id.get(t.id)
        if prev is None:
            by_id[t.id] = t
            added.append(t)
        elif t.author != prev.author and t.author not in prev.co_discoverers:
            prev.co_discoverers.append(t.author)
    return added


def index_results(results: Iterable[ExecResult]) -> ResultIndex:
    """Latest result per (candidate, test)."""
    idx: ResultIndex = {}
    for r in results:
        idx[(r.candidate_id, r.test_id)] = r
    return idx


def _norm_message(msg: str) -> str:
    msg = re.sub(r"(['\"]).*?\1", "<s>", msg.lower())
    msg = re.sub(r"\d+(\.\d+)?", "#", msg)
    return re.sub(r"\s+", " ", msg).strip()[:40]


def cluster_key(r: ExecResult) -> str:
    """(candidate, status, exception_type, normalized message prefix)."""
    return f"{r.candidate_id}|{r.status.value}|{r.exception_type or '-'}|{_norm_message(r.message or r.note)}"


def mandatory_ids(trusted: list[TestCase], tests: list[TestCase]) -> list[str]:
    """Trusted tests + accepted generated tests (never probes)."""
    ids = [t.id for t in trusted]
    ids += sorted(t.id for t in tests if t.mandatory and t.id not in ids)
    return ids


def needs_new_suite(current: Optional[TestSuite], ids: list[str], spec_version: int) -> bool:
    return current is None or current.test_ids != ids or current.spec_version != spec_version


def evaluate(cand_id: str, suite: TestSuite, trusted_ids: set[str], idx: ResultIndex) -> Evaluation:
    """Evaluate one candidate on one (spec_version, suite_version)."""
    passed, failed, missing, clusters = [], [], [], set()
    for tid in suite.test_ids:
        r = idx.get((cand_id, tid))
        if r is None or r.status == ExecStatus.INFRA_ERROR:
            missing.append(tid)
        elif r.status == ExecStatus.PASSED:
            passed.append(tid)
        else:
            failed.append(tid)
            clusters.add(cluster_key(r))
    accepted = [t for t in suite.test_ids if t not in trusted_ids]
    key = RankingKey(
        passes_all_trusted=all(t in passed for t in suite.test_ids if t in trusted_ids),
        passes_all_accepted=all(t in passed for t in accepted),
        accepted_passed=sum(1 for t in accepted if t in passed),
        failure_clusters=len(clusters))
    return Evaluation(candidate_id=cand_id, spec_version=suite.spec_version, suite_version=suite.version,
                      passed=passed, failed=failed, missing=missing, clusters=sorted(clusters), ranking=key)


def rank(evals: list[Evaluation], incumbent: Optional[str]) -> list[Evaluation]:
    """Best first. Order: all trusted > all accepted > #accepted passed > fewer clusters > incumbent > earlier.
    Code length is never a factor. All evaluations must share spec+suite version."""
    if len({(e.spec_version, e.suite_version) for e in evals}) > 1:
        raise ValueError("candidates may only be compared on the same spec_version and suite_version")
    order = {e.candidate_id: i for i, e in enumerate(evals)}
    return sorted(evals, key=lambda e: (e.ranking.as_tuple(), e.candidate_id == incumbent, -order[e.candidate_id]),
                  reverse=True)


def at_least_as_good(new: Evaluation, best: Evaluation) -> bool:
    return new.ranking.as_tuple() >= best.ranking.as_tuple()


def regressions(new: Evaluation, best: Evaluation) -> list[str]:
    """Tests the best passes but the new candidate does not."""
    if (new.spec_version, new.suite_version) != (best.spec_version, best.suite_version):
        raise ValueError("regression check requires the same spec and suite version")
    return [t for t in best.passed if t not in new.passed]


def all_fail(test_id: str, cand_ids: list[str], idx: ResultIndex) -> bool:
    """True if every candidate has a non-infra, non-passing result for the test."""
    rs = [idx.get((c, test_id)) for c in cand_ids]
    return bool(rs) and all(r is not None and r.status not in (ExecStatus.PASSED, ExecStatus.INFRA_ERROR)
                            for r in rs)


def probe_outputs(test_id: str, cand_ids: list[str], idx: ResultIndex) -> dict[str, list[str]]:
    """Distinct observed behaviours on a probe -> candidates showing each (keys are behaviour strings)."""
    groups: dict[str, list[str]] = defaultdict(list)
    for c in cand_ids:
        r = idx.get((c, test_id))
        if r is None or r.status == ExecStatus.INFRA_ERROR:
            continue
        if r.status == ExecStatus.PASSED and r.exception_type is None:
            key = f"returns {r.raw_output_repr}"
        elif r.exception_type:
            key = f"raises {r.exception_type}"
        else:
            key = r.status.value
        groups[key].append(c)
    return dict(groups)


def offense_defense(tests: list[TestCase], candidates: list[Candidate], idx: ResultIndex,
                    suite: Optional[TestSuite]) -> dict[str, dict[str, float]]:
    """INFORMATIONAL ONLY. Offense: distinct accepted failure clusters an agent's tests exposed in OTHER agents'
    candidates (first discoverer credited, ties split among co-discoverers). Defense: accepted passed / run."""
    if suite is None:
        return {}
    agent_of = {c.id: c.agent for c in candidates}
    in_suite = set(suite.test_ids)
    credit: dict[str, float] = defaultdict(float)
    seen_clusters: set[str] = set()
    for t in sorted((t for t in tests if t.id in in_suite and t.trust != Trust.TRUSTED),
                    key=lambda t: (t.created_iteration, t.id)):
        finders = [t.author] + t.co_discoverers
        for c in candidates:
            r = idx.get((c.id, t.id))
            if r is None or r.status in (ExecStatus.PASSED, ExecStatus.INFRA_ERROR):
                continue
            key = cluster_key(r)
            if key in seen_clusters:
                continue
            others = [f for f in finders if f != agent_of[c.id]]
            if not others:
                continue
            seen_clusters.add(key)
            for f in others:
                credit[f] += 1.0 / len(others)
    out: dict[str, dict[str, float]] = {}
    for agent in sorted({c.agent for c in candidates}):
        mine = [c.id for c in candidates if c.agent == agent]
        run = [idx[(cid, tid)] for cid in mine for tid in suite.test_ids if (cid, tid) in idx]
        ok = sum(1 for r in run if r.status == ExecStatus.PASSED)
        out[agent] = {"offense": round(credit.get(agent, 0.0), 2), "defense": round(ok / len(run), 3) if run else 0.0}
    return out


def status_counts(tests: list[TestCase]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for t in tests:
        counts[t.status.value] += 1
    return dict(counts)


def pending_pairs(cand_ids: list[str], tests: list[TestCase], idx: ResultIndex) -> dict[str, list[TestCase]]:
    """Per candidate, the runnable tests (not rejected/unresolved) without a non-infra result yet."""
    runnable = [t for t in tests if t.status not in (TestStatus.REJECTED,) and "malformed" not in " ".join(t.flags)]
    out: dict[str, list[TestCase]] = {}
    for c in cand_ids:
        todo = [t for t in runnable if (c, t.id) not in idx or idx[(c, t.id)].status == ExecStatus.INFRA_ERROR]
        if todo:
            out[c] = todo
    return out
