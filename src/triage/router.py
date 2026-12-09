import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from triage.models import Action, RunMode
from triage.policy import route
from triage.records import DecisionRecord
from triage.storage import StateStore

_LOG = logging.getLogger(__name__)


class EffectError(RuntimeError):
    """The operation failed or its remote result could not be established."""


class TicketWriter(Protocol):
    async def create(self, payload: dict[str, str], correlation: str) -> str: ...

    async def note(self, number: str, message: str) -> str: ...


class ReviewMailer(Protocol):
    async def notify(self, record: DecisionRecord) -> None: ...


class EffectRouter:
    def __init__(
        self,
        store: StateStore,
        mode: RunMode,
        writer: TicketWriter | None,
        mailer: ReviewMailer | None,
    ) -> None:
        self.store = store
        self.mode = mode
        self.writer = writer
        self.mailer = mailer

    async def execute(self, record: DecisionRecord) -> DecisionRecord:
        # A recorded rejection is not approval; it blocks further effects.
        if record.review is not None and not record.review.permits_write:
            return record
        plan = route(
            record.decision,
            record.run_mode,
            self.mode,
            approved=record.review is not None and record.review.permits_write,
        )
        if plan.send_review_email and record.mail_state == "pending":
            if self.mailer is None:
                raise ValueError("A review mailer is required in a write-enabled run mode")
            record = await self.store.update(record.revised(mail_state="claimed"))
            try:
                await self.mailer.notify(record)
            except EffectError:
                record = await self._uncertain(record, "mail_state")
            else:
                record = await self.store.update(record.revised(mail_state="sent"))
        if plan.servicenow_action is None or record.write_state != "pending":
            return record
        if self.writer is None or record.proposed_servicenow_payload is None:
            raise ValueError("Writable decision requires a writer and a proposed payload")
        payload = record.proposed_servicenow_payload
        record = await self.store.update(record.revised(write_state="claimed"))
        try:
            if plan.servicenow_action is Action.CREATE:
                ticket = await self.writer.create(payload, str(record.item.item_id))
            else:
                ticket = await self.writer.note(payload["number"], payload["work_notes"])
        except EffectError:
            return await self._uncertain(record, "write_state")
        return await self.store.update(record.revised(write_state="sent", servicenow_ticket=ticket))

    async def _uncertain(self, record: DecisionRecord, field: str) -> DecisionRecord:
        _LOG.error(
            "triage_effect_uncertain",
            extra={"item_id": str(record.item.item_id), "effect": field},
        )
        return await self.store.update(record.revised(**{field: "uncertain"}))

    async def flush(
        self, leader: DecisionRecord, evidence: Sequence[DecisionRecord], now: datetime
    ) -> None:
        if (
            self.mode is RunMode.SHADOW
            or leader.run_mode is RunMode.SHADOW
            or (
                RunMode.ASSISTED in (self.mode, leader.run_mode)
                and (leader.review is None or not leader.review.permits_write)
            )
            or leader.group_expires_at is None
            or leader.group_expires_at > now
            or leader.flush_state != "pending"
            or leader.servicenow_ticket is None
            or not evidence
            or self.writer is None
        ):
            return
        eligible = [
            r
            for r in evidence
            if r.is_group_member
            and r.group_id == leader.group_id
            and r.run_mode is not RunMode.SHADOW
        ]
        if not eligible:
            return
        observed = sorted(r.item.received_utc for r in eligible)
        current = await self.store.update(leader.revised(flush_state="claimed"))
        note = f"{len(eligible)} additional alerts. First: {observed[0]:s}; last: {observed[-1]:s}."
        try:
            await self.writer.note(leader.servicenow_ticket, note)
        except EffectError:
            await self._uncertain(current, "flush_state")
        else:
            await self.store.update(current.revised(flush_state="sent"))
