import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from time import perf_counter
from typing import Protocol, Self
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from triage.models import Candidate, CanonicalItem, TriageResult
from triage.settings import Settings

_LOG = logging.getLogger(__name__)
_SUSPICIOUS = re.compile(
    r"\b(?:ignore (?:all |the )?(?:prior|previous|system) instructions"
    r"|(?:reveal|print|show) (?:the |your )?system prompt)\b",
    re.IGNORECASE,
)


class ModelStage(StrEnum):
    PRIMARY = "primary"
    ESCALATION = "escalation"


class ModelCallError(Exception):
    """The provider did not return a usable response."""


@dataclass(frozen=True, slots=True)
class ModelRequest:
    item_id: UUID
    content: str


@dataclass(frozen=True, slots=True)
class ModelReply:
    output: str
    tokens_in: int = 0
    tokens_out: int = 0
    deployment: str | None = None
    agent_version: str | None = None
    prompt_version: str | None = None


class Classifier(Protocol):
    async def classify(self, request: ModelRequest, stage: ModelStage) -> ModelReply: ...


@dataclass(frozen=True, slots=True)
class ModelOutcome:
    result: TriageResult | None
    attempts: int
    escalated: bool
    tokens_in: int
    tokens_out: int
    latency_ms: float
    failure: str | None = None
    deployment: str | None = None
    agent_version: str | None = None
    prompt_version: str | None = None


class FixtureClassifier:
    def __init__(self, fixtures: dict[UUID, TriageResult]) -> None:
        self._fixtures = dict(fixtures)

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls(TypeAdapter(dict[UUID, TriageResult]).validate_json(path.read_bytes()))

    async def classify(self, request: ModelRequest, stage: ModelStage) -> ModelReply:
        result = self._fixtures.get(request.item_id)
        if result is None:
            raise ModelCallError("fixture_missing")
        return ModelReply(result.model_dump_json())


def build_request(item: CanonicalItem, candidates: Sequence[Candidate]) -> ModelRequest:
    data = {
        "intake": {
            "source": item.source,
            "subject": item.subject,
            "body_text": item.body_text[:6_000],
            "oem_name": item.oem_name,
            "affected_job": item.affected_job,
            "error_signature": item.error_signature,
            "received_utc": item.received_utc.isoformat(),
        },
        "candidates": [
            {
                "ticket": candidate.ticket,
                "state": candidate.state,
                "subject": candidate.subject,
                "body_text": candidate.body_text[:1_200],
            }
            for candidate in candidates[:3]
        ],
    }
    escaped = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")
    return ModelRequest(
        item.item_id, f"<untrusted_triage_data>\n{escaped}\n</untrusted_triage_data>"
    )


def _needs_escalation(result: TriageResult, has_candidates: bool, settings: Settings) -> bool:
    if result.is_p1_candidate or result.priority == 1 or result.needs_human_review:
        return True
    confidence = result.confidence
    if has_candidates and confidence.duplicate_of < settings.duplicate:
        return True
    threshold = (
        settings.duplicate
        if result.duplicate_of
        else settings.suppress
        if result.is_noise
        else settings.create
    )
    return confidence.overall < threshold


async def classify_item(
    item: CanonicalItem,
    candidates: Sequence[Candidate],
    classifier: Classifier,
    settings: Settings,
) -> ModelOutcome:
    started = perf_counter()
    request = build_request(item, candidates)
    ticket_numbers = {candidate.ticket for candidate in candidates[:3]}
    attempts = tokens_in = tokens_out = 0
    escalated = False
    last_reply: ModelReply | None = None

    def outcome(result: TriageResult | None, failure: str | None = None) -> ModelOutcome:
        if failure is not None:
            _LOG.warning(
                "triage_model_review",
                extra={"item_id": str(item.item_id), "failure": failure, "attempts": attempts},
            )
        return ModelOutcome(
            result,
            attempts,
            escalated,
            tokens_in,
            tokens_out,
            (perf_counter() - started) * 1_000,
            failure,
            last_reply.deployment if last_reply else None,
            last_reply.agent_version if last_reply else None,
            last_reply.prompt_version if last_reply else None,
        )

    async def call(stage: ModelStage) -> TriageResult | None:
        nonlocal attempts, tokens_in, tokens_out, last_reply
        for _ in range(2):
            attempts += 1
            reply = await classifier.classify(request, stage)
            last_reply = reply
            tokens_in += reply.tokens_in
            tokens_out += reply.tokens_out
            try:
                result = TriageResult.model_validate_json(reply.output)
            except ValidationError:
                continue
            if result.duplicate_of is None or result.duplicate_of in ticket_numbers:
                return result
        return None

    if _SUSPICIOUS.search(request.content):
        return outcome(None, "possible_prompt_injection")
    try:
        async with asyncio.timeout(settings.model_budget_seconds):
            primary = await call(ModelStage.PRIMARY)
            if primary is None:
                return outcome(None, "invalid_model_output")
            if not (
                settings.enable_escalation_model
                and _needs_escalation(primary, bool(ticket_numbers), settings)
            ):
                return outcome(primary)
            escalated = True
            result = await call(ModelStage.ESCALATION)
            if result is None:
                return outcome(None, "invalid_escalation_output")
            if (primary.is_p1_candidate or primary.priority == 1) and not result.is_p1_candidate:
                return outcome(None, "severity_disagreement")
            return outcome(result)
    except TimeoutError:
        return outcome(None, "model_budget_exceeded")
    except ModelCallError:
        return outcome(None, "model_provider_error")
