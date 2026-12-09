import math
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from triage.models import Action, Score


class LatencyTargets(BaseModel):
    p1: float
    csr: float
    alert: float | None = None


class Criteria(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_p1_recall: Score
    min_suppression_precision: Score
    min_actionable_recall: Score
    min_duplicate_precision: Score
    min_duplicate_recall: Score
    min_category_accuracy: Score
    min_priority_accuracy: Score
    min_assignment_group_accuracy: Score
    max_review_rate: Score
    p95_latency_ceiling_seconds: LatencyTargets
    consecutive_days: Annotated[int, Field(ge=1)]
    min_labeled_samples_per_metric: Annotated[int, Field(ge=1)] = 1

    @classmethod
    def load(cls, path: Path) -> "Criteria":
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class Observation(BaseModel):
    expected: Action
    predicted: Action
    expected_p1: bool = False
    predicted_p1: bool = False
    expected_ticket: str | None = None
    predicted_ticket: str | None = None
    requires_review: bool = False
    latency_segment: Literal["p1", "csr", "alert"]
    seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    expected_fields: dict[str, str] = Field(default_factory=dict)
    predicted_fields: dict[str, str] = Field(default_factory=dict)


class Metric(BaseModel):
    value: float | None
    count: int


def _rate(values: list[bool]) -> Metric:
    return Metric(value=sum(values) / len(values) if values else None, count=len(values))


def _p95(values: list[float]) -> Metric:
    ordered = sorted(values)
    return Metric(
        value=ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
        count=len(ordered),
    )


def measure(rows: list[Observation]) -> dict[str, Metric]:
    actionable = (Action.CREATE, Action.WORK_NOTE)

    def duplicate(row: Observation) -> bool:
        return (
            row.expected is Action.WORK_NOTE
            and row.predicted is Action.WORK_NOTE
            and row.expected_ticket is not None
            and row.expected_ticket == row.predicted_ticket
        )

    metrics = {
        "p1_recall": _rate([r.predicted_p1 for r in rows if r.expected_p1]),
        "suppression_precision": _rate(
            [r.expected is Action.SUPPRESS for r in rows if r.predicted is Action.SUPPRESS]
        ),
        "actionable_recall": _rate(
            [r.predicted in actionable for r in rows if r.expected in actionable]
        ),
        "duplicate_precision": _rate(
            [duplicate(r) for r in rows if r.predicted is Action.WORK_NOTE]
        ),
        "duplicate_recall": _rate([duplicate(r) for r in rows if r.expected is Action.WORK_NOTE]),
        "review_rate": _rate([r.requires_review for r in rows]),
    }
    for field in ("category", "priority", "assignment_group"):
        metrics[f"{field}_accuracy"] = _rate(
            [
                r.predicted is Action.CREATE
                and r.predicted_fields.get(field) == r.expected_fields[field]
                for r in rows
                if r.expected is Action.CREATE and field in r.expected_fields
            ]
        )
    for segment in ("p1", "csr", "alert"):
        metrics[f"p95_{segment}"] = _p95([r.seconds for r in rows if r.latency_segment == segment])
    return metrics


def failures(metrics: dict[str, Metric], criteria: Criteria) -> list[str]:
    checks: list[tuple[str, float, str]] = []
    for name in Criteria.model_fields:
        if name.startswith(("min_", "max_")) and name != "min_labeled_samples_per_metric":
            bound, _, metric = name.partition("_")
            checks.append((metric, getattr(criteria, name), bound))
    for segment, limit in criteria.p95_latency_ceiling_seconds.model_dump().items():
        if limit is not None:
            checks.append((f"p95_{segment}", limit, "strict_max"))
    errors = []
    for key, threshold, bound in checks:
        metric_value = metrics.get(key)
        if (
            metric_value is None
            or metric_value.value is None
            or metric_value.count < criteria.min_labeled_samples_per_metric
        ):
            errors.append(f"{key}: insufficient evidence")
            continue
        value = metric_value.value
        if (
            (bound == "min" and value < threshold)
            or (bound == "max" and value > threshold)
            or (bound == "strict_max" and value >= threshold)
        ):
            errors.append(f"{key}: {value:.4f} violates {bound} {threshold:g}")
    return errors
