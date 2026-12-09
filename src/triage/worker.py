import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from time import perf_counter
from typing import Protocol

from pydantic import ValidationError

from triage.llm import Classifier, classify_item
from triage.models import (
    Action,
    Candidate,
    CanonicalItem,
    PolicyDecision,
    Source,
    TicketState,
    TriageResult,
)
from triage.normalize import fingerprint
from triage.policy import decide
from triage.records import DecisionRecord, Group, ModelAudit
from triage.retrieval import IncidentSearch, retrieve
from triage.rules import RuleEngine, has_critical_signal, may_group
from triage.settings import Settings
from triage.storage import StateConflict, StateStore

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Delivery:
    body: bytes
    identity: str
    session: str


class Consumer(Protocol):
    async def receive(self) -> Delivery | None: ...

    async def settle(self, *, status: str) -> None: ...


class Publisher(Protocol):
    async def publish(self, item: CanonicalItem) -> None: ...


class Outputs(Protocol):
    async def execute(self, record: DecisionRecord) -> DecisionRecord: ...


def _payload(
    item: CanonicalItem, decision: PolicyDecision, result: TriageResult | None
) -> dict[str, str] | None:
    if decision.policy_action is Action.WORK_NOTE and decision.related_ticket and result:
        return {"number": decision.related_ticket, "work_notes": result.work_note or ""}
    if decision.policy_action is not Action.CREATE:
        return None
    description = (result.proposed_description if result else None) or item.body_text
    if decision.related_ticket:
        description = f"Related closed incident: {decision.related_ticket}\n{description}"
    payload = {
        "short_description": (
            (result.proposed_short_description if result else None)
            or item.subject
            or "Critical incident"
        )[:160],
        "description": description[:4000],
        "priority": str(decision.forced_priority or (result.priority if result else None) or 3),
    }
    if result:
        for field in ("category", "subcategory", "urgency", "impact", "assignment_group"):
            value = getattr(result, field)
            if value is not None:
                payload[field] = str(value)
    if decision.forced_priority == 1:
        payload.update({"urgency": "1", "impact": "1"})
    return payload


class Worker:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        search: IncidentSearch,
        classifier: Classifier,
        rules: RuleEngine,
        outputs: Outputs | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.search = search
        self.classifier = classifier
        self.rules = rules
        self.outputs = outputs

    async def process(self, item: CanonicalItem) -> DecisionRecord:
        started = perf_counter()
        day = item.received_utc.date().isoformat()
        prior = await self.store.get(item.item_id, day)
        if prior is not None:
            if prior.item != item:
                raise ValueError("An existing decision has conflicting intake for item_id")
            return await self.outputs.execute(prior) if self.outputs else prior

        evaluation = self.rules.evaluate(item)
        evaluated_at = perf_counter()
        stage_latency_ms = {"rules_and_lookup": (evaluated_at - started) * 1000}
        hit = evaluation.matched
        group: Group | None = None
        follower = False
        if may_group(item, evaluation, self.settings.grouping_window_seconds):
            current = await self.store.group(item.fingerprint)
            if current is None or item.received_utc >= current.expires_at:
                seconds = self.settings.grouping_window_seconds
                group = Group(
                    fingerprint=item.fingerprint,
                    leader=item.item_id,
                    received_date=day,
                    opened_at=item.received_utc,
                    expires_at=item.received_utc + timedelta(seconds=seconds),
                    ttl=seconds + 600,
                )
                await self.store.open_group(group, current)
            elif current.contains(item.received_utc):
                group = current
                follower = current.leader != item.item_id
        candidates: tuple[Candidate, ...] = ()
        model = ModelAudit()
        if follower:
            assert group is not None
            leader = await self.store.get(group.leader, group.received_date)
            if leader is None:
                raise StateConflict("Grouping leader has not committed a decision")
            decision = PolicyDecision(
                policy_action=Action.SUPPRESS,
                requires_review=False,
                reason="coalesced_group_evidence",
            )
        elif hit or has_critical_signal(item, evaluation) or item.source is Source.SERVICENOW:
            decision = decide(item, evaluation, None, (), self.settings)
        else:
            search_started = perf_counter()
            candidates = await retrieve(self.search, item, self.settings.duplicate_window_hours)
            stage_latency_ms["search"] = (perf_counter() - search_started) * 1000
            outcome = await classify_item(item, candidates, self.classifier, self.settings)
            stage_latency_ms["model"] = outcome.latency_ms
            model = ModelAudit(
                output=outcome.result,
                attempts=outcome.attempts,
                escalated=outcome.escalated,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                latency_ms=outcome.latency_ms,
                failure=outcome.failure,
                deployment=outcome.deployment,
                agent_version=outcome.agent_version,
                prompt_version=outcome.prompt_version,
            )
            decision = decide(item, evaluation, outcome.result, candidates, self.settings)
            if decision.policy_action is Action.WORK_NOTE and not any(
                c.state is TicketState.OPEN and c.ticket == decision.related_ticket
                for c in candidates
            ):
                raise AssertionError("Policy returned an unverified work-note target")
        record = await self.store.insert(
            DecisionRecord(
                item=item,
                decision=decision,
                run_mode=self.settings.run_mode,
                rules_version=evaluation.version,
                rule_matched=hit.id if hit else None,
                rules_matched=tuple(match.id for match in evaluation.matches),
                group_id=group.leader if group else None,
                group_expires_at=group.expires_at if group else None,
                is_group_member=follower,
                model=model,
                candidates=candidates,
                latency_ms=(perf_counter() - started) * 1000,
                stage_latency_ms=stage_latency_ms,
                proposed_servicenow_payload=_payload(item, decision, model.output),
            )
        )
        _LOG.info(
            "triage_decision",
            extra={"item_id": str(item.item_id), "action": decision.policy_action},
        )
        return await self.outputs.execute(record) if self.outputs else record

    async def consume(self, consumer: Consumer) -> bool:
        delivery = await consumer.receive()
        if delivery is None:
            return False
        try:
            item = CanonicalItem.model_validate_json(delivery.body)
            expected = fingerprint(
                oem_name=item.oem_name,
                affected_job=item.affected_job,
                error_signature=item.error_signature,
                source=item.source,
            )
            if delivery.session != item.session_id or str(item.item_id) != delivery.identity:
                raise ValueError("Queue metadata mismatches the canonical body")
            if expected != item.fingerprint:
                raise ValueError("Canonical fingerprint does not match normalized intake")
        except (ValidationError, ValueError):
            _LOG.warning("triage_invalid_message")
            await consumer.settle(status="invalid")
            return True
        try:
            await self.process(item)
        except Exception as error:
            # The broker owns retry counts and DLQ state. Do not log input or exception bodies.
            _LOG.error(
                "triage_retry",
                extra={"item_id": str(item.item_id), "error_type": type(error).__name__},
            )
            await consumer.settle(status="retry")
        else:
            await consumer.settle(status="complete")
        return True


async def drive(worker: Worker, consumer: Consumer, *, once: bool = False) -> None:
    while True:
        received = await worker.consume(consumer)
        if not received:
            if once:
                break
            await asyncio.sleep(0.5)
