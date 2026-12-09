import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from triage.models import Action, RunMode, Source
from triage.records import DecisionRecord

type Sort = Literal["received", "source", "action", "priority", "confidence", "queue", "reviewed"]
type Collection = Literal["audit", "metrics", "review_feedback", "reconciliation"]

OUTCOMES: dict[str, tuple[str, ...]] = {
    "correct": ("matched",),
    "mismatch": (
        "field_mismatch",
        "matched_mapping_unverified",
        "ambiguous_match",
        "missing_matching_metadata",
        "matched_requires_review",
        "possible_duplicate_requires_confirmation",
        "unverified",
    ),
    "missed_noise": ("proposed_create_without_match",),
    "false_suppression": ("potential_false_suppression",),
}


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    start: date | None = None
    end: date | None = None
    source: Source | None = None
    action: Action | None = None
    category: Annotated[str, Field(max_length=100)] = ""
    priority: Annotated[int, Field(ge=1, le=4)] | None = None
    group: Annotated[str, Field(max_length=100)] = ""
    p1: bool | None = None
    min_confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    max_confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    review: Literal["pending", "completed", "not_needed"] | None = None
    outcome: Annotated[str, Field(max_length=100)] = ""
    mode: RunMode | None = None
    q: Annotated[str, Field(max_length=160)] = ""
    ticket: Annotated[str, Field(max_length=40)] = ""
    sort: Sort = "received"
    direction: Literal["asc", "desc"] = "desc"
    reviewer: str | None = Field(default=None, exclude=True)
    bursts: bool = Field(default=False, exclude=True)
    reconciled: bool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def ranges(self) -> "Filters":
        if self.start and self.end and self.start > self.end:
            raise ValueError("Invalid date range")
        if self.min_confidence is not None and self.max_confidence is not None:
            if self.min_confidence > self.max_confidence:
                raise ValueError("Invalid confidence range")
        return self

    def conditions(self) -> list[tuple[str, str, object]]:
        rules: list[tuple[str, str, object]] = []
        for field in (
            "source",
            "action",
            "category",
            "priority",
            "group",
            "p1",
            "review",
            "mode",
            "reviewer",
        ):
            value = getattr(self, field)
            if value is not None and value != "":
                rules.append((field, "=", value))
        for field, op, value in (
            ("day", ">=", self.start.isoformat() if self.start else None),
            ("day", "<=", self.end.isoformat() if self.end else None),
            ("confidence", ">=", self.min_confidence),
            ("confidence", "<=", self.max_confidence),
        ):
            if value is not None:
                rules.append((field, op, value))
        if self.ticket:
            rules.append(("tickets", "array", self.ticket.upper()))
        if self.q:
            rules.append(("search", "contains", self.q.lower()))
        if self.outcome:
            rules.append(("outcome", "one_of", OUTCOMES.get(self.outcome, (self.outcome,))))
        if self.reconciled:
            rules.append(("reconciled", "=", True))
        if self.bursts:
            rules.append(("leader", "=", True))
        return rules

    def signature(self) -> str:
        values = [self.conditions(), self.sort, self.direction]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:20]


def cursor_encode(filters: Filters, key: str) -> str:
    return base64.urlsafe_b64encode(f"{filters.signature()}:{key}".encode()).decode().rstrip("=")


def cursor_decode(filters: Filters, token: str | None) -> str | None:
    if token is None:
        return None
    try:
        if len(token) > 1024:
            raise ValueError
        signature, key = (
            base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            .decode()
            .split(":", 1)
        )
        if signature != filters.signature() or not key or len(key) > 512:
            raise ValueError
        return key
    except (ValueError, UnicodeError, binascii.Error):
        raise ValueError("Invalid continuation token for these filters") from None


def fields(record: DecisionRecord) -> dict[str, object]:
    proposal = record.proposed_servicenow_payload or {}
    output = record.model.output
    action = record.decision.policy_action
    priority = record.decision.forced_priority or (
        int(proposal["priority"])
        if proposal.get("priority") in ("1", "2", "3", "4")
        else output.priority
        if output
        else None
    )
    category = proposal.get("category") or (output.category if output else None) or ""
    group = proposal.get("assignment_group") or (output.assignment_group if output else None) or ""
    confidence = output.confidence.overall if output else -1.0
    tickets = list(
        dict.fromkeys(
            t.upper()
            for t in (
                record.servicenow_ticket,
                record.actual_ticket,
                record.decision.related_ticket,
                *(c.ticket for c in record.candidates),
            )
            if t
        )
    )
    pending = (
        not record.is_group_member
        and record.review is None
        and (
            record.decision.requires_review
            or (record.run_mode is RunMode.ASSISTED and action in (Action.CREATE, Action.WORK_NOTE))
        )
    )
    stamp = record.item.received_utc.isoformat(timespec="microseconds")
    key = f"{stamp}|{record.item.item_id}"
    return {
        "day": record.received_date,
        "source": record.item.source,
        "action": action,
        "category": category,
        "priority": priority or 0,
        "group": group,
        "p1": priority == 1,
        "confidence": confidence,
        "review": "completed" if record.review else "pending" if pending else "not_needed",
        "reviewer": record.review.reviewer if record.review else "",
        "outcome": record.reconciliation or "",
        "reconciled": record.reconciliation is not None,
        "mode": record.run_mode,
        "leader": record.group_id == record.item.item_id,
        "tickets": tickets,
        "search": " ".join(
            (
                record.item.source,
                action,
                record.run_mode,
                str(record.item.item_id),
                record.item.fingerprint,
                *tickets,
            )
        ).lower(),
        "sort_received": key,
        "sort_source": f"{record.item.source}|{key}",
        "sort_action": f"{action}|{key}",
        "sort_priority": f"{priority or 0}|{key}",
        "sort_confidence": f"{confidence + 1:.12f}|{key}",
        "sort_queue": f"{int(priority == 1)}|{key}",
        "sort_reviewed": (
            f"{record.review.reviewed_at.isoformat(timespec='microseconds')}|{key}"
            if record.review
            else key
        ),
    }


@dataclass(frozen=True)
class DecisionPage:
    items: list[DecisionRecord]
    continuation: str | None
