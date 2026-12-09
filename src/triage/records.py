from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field

from triage.models import (
    Action,
    Candidate,
    CanonicalItem,
    Contract,
    PolicyDecision,
    RunMode,
    TriageResult,
)


class Group(Contract):
    fingerprint: str
    leader: UUID
    received_date: str
    opened_at: AwareDatetime
    expires_at: AwareDatetime
    ttl: int

    def contains(self, timestamp: datetime) -> bool:
        return self.opened_at <= timestamp < self.expires_at


class ModelAudit(Contract):
    output: TriageResult | None = None
    attempts: int = 0
    escalated: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0
    failure: str | None = None
    deployment: str | None = None
    agent_version: str | None = None
    prompt_version: str | None = None


class Review(Contract):
    reviewer: str
    reviewed_at: AwareDatetime
    reason: str
    approved: bool
    verdict: Literal["agree", "correct", "reject"] = "agree"
    prior_action: Action | None = None
    prior_model: dict[str, object] | None = None
    prior_payload: dict[str, str] | None = None
    prior_ticket: str | None = None
    write_authorized: bool | None = None

    @property
    def permits_write(self) -> bool:
        return self.approved and self.write_authorized is not False


class DecisionRecord(Contract):
    item: CanonicalItem
    decision: PolicyDecision
    run_mode: RunMode
    rules_version: str
    rule_matched: str | None
    rules_matched: tuple[str, ...] = ()
    group_id: UUID | None = None
    group_expires_at: AwareDatetime | None = None
    is_group_member: bool = False
    candidates: tuple[Candidate, ...] = ()
    model: ModelAudit = ModelAudit()
    latency_ms: float = 0
    stage_latency_ms: dict[str, float] = Field(default_factory=dict)
    proposed_servicenow_payload: dict[str, str] | None = None
    review: Review | None = None
    mail_state: str = "pending"
    write_state: str = "pending"
    flush_state: str = "pending"
    servicenow_ticket: str | None = None
    revision: int = 0
    reconciliation: str | None = None
    actual_ticket: str | None = None
    actual_fields: dict[str, str] | None = None

    @property
    def received_date(self) -> str:
        return self.item.received_utc.date().isoformat()

    def revised(self, **changes: object) -> Self:
        return self.model_copy(update={"revision": self.revision + 1, **changes})
