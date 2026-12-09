import math
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Self

from pydantic import BaseModel, Field

from jobs.evaluation import Criteria, Metric, failures
from triage.catalog import fields
from triage.records import DecisionRecord
from triage.storage import StateStore


class DailyMetrics(BaseModel):
    received_date: date
    sources: dict[str, int] = Field(default_factory=dict)
    actions: dict[str, int] = Field(default_factory=dict)
    latency: dict[str, dict[int, int]] = Field(default_factory=dict)
    p1: int = 0
    noise: int = 0
    duplicates: int = 0
    review: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    @classmethod
    def combine(cls, day: date, rows: list[Self]) -> Self:
        result = cls(received_date=day)
        for row in rows:
            for dest, values in ((result.sources, row.sources), (result.actions, row.actions)):
                for key, count in values.items():
                    dest[key] = dest.get(key, 0) + count
            for source, bins in row.latency.items():
                histogram = result.latency.setdefault(source, {})
                for bucket, quantity in bins.items():
                    histogram[bucket] = histogram.get(bucket, 0) + quantity
            result.p1 += row.p1
            result.noise += row.noise
            result.duplicates += row.duplicates
            result.review += row.review
            result.tokens_in += row.tokens_in
            result.tokens_out += row.tokens_out
        return result

    def percentile(self, source: str, fraction: float) -> str:
        bins = self.latency.get(source, {})
        rank = math.ceil(sum(bins.values()) * fraction)
        for bucket, count in sorted(bins.items()):
            rank -= count
            if rank <= 0:
                return "120 s or more" if bucket == 1200 else f"{bucket / 10:.1f} s"
        return "Unavailable"


class VerifiedEvidence(BaseModel):
    validation_day: date
    human_verified: bool
    false_suppressions: int
    metrics: dict[str, Metric]


def assess_day(evidence: VerifiedEvidence, criteria: Criteria, day: date) -> list[str]:
    checks = failures(evidence.metrics, criteria)
    if evidence.validation_day != day or not evidence.human_verified or evidence.false_suppressions:
        checks.append("Evidence not verified or false suppression found")
    return checks


async def dashboard_evidence(
    store: StateStore, criteria: Criteria, last_day: date
) -> tuple[VerifiedEvidence | None, list[str]]:
    latest = None
    gaps = []
    for offset in range(criteria.consecutive_days):
        day = last_day - timedelta(days=offset)
        body = await store.load_doc("metrics", "verified", day.isoformat())
        if body is None:
            gaps.append(f"{day}: verified metrics unavailable")
        else:
            evidence = VerifiedEvidence.model_validate(body)
            latest = latest or evidence
            gaps.extend(f"{day}: {issue}" for issue in assess_day(evidence, criteria, day))
    return latest, gaps


async def aggregate_day(store: StateStore, day: date) -> DailyMetrics:
    sources: Counter[str] = Counter()
    actions: Counter[str] = Counter()
    latency: defaultdict[str, Counter[int]] = defaultdict(Counter)
    result = DailyMetrics(received_date=day)
    async for record in store.records(day.isoformat()):
        _count(record, result, sources, actions, latency)
    result.sources, result.actions = dict(sources), dict(actions)
    result.latency = {key: dict(bins) for key, bins in latency.items()}
    await store.save_doc("metrics", {"id": "operational", **result.model_dump(mode="json")})
    return result


def _count(
    record: DecisionRecord,
    result: DailyMetrics,
    sources: Counter[str],
    actions: Counter[str],
    latency: defaultdict[str, Counter[int]],
) -> None:
    sources[record.item.source] += 1
    action = (
        record.review.prior_action
        if record.review and record.review.prior_action
        else (record.decision.policy_action)
    )
    actions[action] += 1
    latency[record.item.source][min(1200, max(0, math.ceil(record.latency_ms / 100)))] += 1
    result.p1 += fields(record)["p1"] is True
    result.noise += action == "suppress" and not record.is_group_member
    result.duplicates += action == "work_note" or record.is_group_member
    result.review += (
        record.review is not None
        or record.decision.requires_review
        or action == "review"
        or (record.run_mode == "assisted" and action in ("create", "work_note"))
    )
    result.tokens_in += record.model.tokens_in
    result.tokens_out += record.model.tokens_out
