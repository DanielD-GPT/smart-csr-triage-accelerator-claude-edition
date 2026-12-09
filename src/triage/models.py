from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

type Priority = Literal[1, 2, 3, 4]
type Severity = Literal[1, 2, 3]
type Score = Annotated[float, Field(ge=0, le=1)]
type ShortText = Annotated[str, StringConstraints(min_length=1, max_length=160)]
type Label = Annotated[str, StringConstraints(min_length=1, max_length=100)]
type TicketNumber = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_-]{1,39}$")]
type Fingerprint = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type RawRef = Annotated[
    str,
    StringConstraints(
        pattern=r"^raw/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.[A-Za-z0-9_-]+)?$",
        max_length=512,
    ),
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Source(StrEnum):
    ALERT_MAILBOX = "alert_mailbox"
    CSR = "csr"
    SERVICENOW = "servicenow"


class RunMode(StrEnum):
    SHADOW = "shadow"
    ASSISTED = "assisted"
    LIVE = "live"


class Action(StrEnum):
    CREATE = "create"
    WORK_NOTE = "work_note"
    SUPPRESS = "suppress"
    REVIEW = "review"


class TicketState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class AttachmentMeta(Contract):
    name: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    content_type: Annotated[str, StringConstraints(max_length=127)]
    size_bytes: Annotated[int, Field(ge=0)]


class CanonicalItem(Contract):
    item_id: UUID
    source: Source
    received_utc: AwareDatetime
    subject: Annotated[str, StringConstraints(max_length=512)]
    body_text: Annotated[str, StringConstraints(max_length=16_384)]
    sender: Annotated[str, StringConstraints(max_length=320)]
    oem_name: Annotated[str, StringConstraints(max_length=160)]
    affected_job: Annotated[str, StringConstraints(max_length=160)]
    error_signature: Annotated[str, StringConstraints(max_length=512)]
    raw_ref: RawRef
    csr_id: Annotated[str, StringConstraints(min_length=1, max_length=160)] | None
    attachments_meta: Annotated[tuple[AttachmentMeta, ...], Field(max_length=25)]
    fingerprint: Fingerprint
    session_id: Fingerprint
    priority_hint: Priority | None
    schema_version: Literal["1.0"]

    @field_validator("received_utc")
    @classmethod
    def convert_to_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def matching_session(self) -> Self:
        if self.session_id != self.fingerprint:
            raise ValueError("session_id must equal fingerprint")
        return self


class Candidate(Contract):
    ticket: TicketNumber
    state: TicketState
    score: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    subject: Annotated[str, StringConstraints(max_length=512)]
    body_text: Annotated[str, StringConstraints(max_length=16_384)]
    closed_at: AwareDatetime | None = None


class FieldConfidence(Contract):
    overall: Score
    is_actionable: Score
    is_noise: Score
    is_p1_candidate: Score
    category: Score
    subcategory: Score
    priority: Score
    urgency: Score
    impact: Score
    assignment_group: Score
    duplicate_of: Score
    proposed_short_description: Score
    proposed_description: Score
    work_note: Score


class TriageResult(Contract):
    is_actionable: bool
    is_noise: bool
    is_p1_candidate: bool
    category: Label | None
    subcategory: Label | None
    priority: Priority | None
    urgency: Severity | None
    impact: Severity | None
    assignment_group: Label | None
    duplicate_of: TicketNumber | None
    duplicate_reason: Annotated[str, StringConstraints(max_length=500)] | None
    confidence: FieldConfidence
    proposed_short_description: ShortText | None
    proposed_description: Annotated[str, StringConstraints(min_length=1, max_length=4_000)] | None
    work_note: Annotated[str, StringConstraints(min_length=1, max_length=2_000)] | None
    rationale: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    needs_human_review: bool
    review_reason: Annotated[str, StringConstraints(max_length=500)] | None


class PolicyDecision(Contract):
    policy_action: Action
    requires_review: bool
    reason: str
    related_ticket: TicketNumber | None = None
    forced_priority: Priority | None = None
