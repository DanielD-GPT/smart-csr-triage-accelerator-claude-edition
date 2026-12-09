from collections.abc import Sequence
from dataclasses import dataclass

from triage.models import (
    Action,
    Candidate,
    CanonicalItem,
    PolicyDecision,
    RunMode,
    Source,
    TicketState,
    TriageResult,
)
from triage.rules import RuleAction, RuleEvaluation, has_critical_signal
from triage.settings import Thresholds


def _review(reason: str) -> PolicyDecision:
    return PolicyDecision(policy_action=Action.REVIEW, requires_review=True, reason=reason)


def _p1(reason: str) -> PolicyDecision:
    return PolicyDecision(
        policy_action=Action.CREATE, requires_review=True, reason=reason, forced_priority=1
    )


def _create_ready(result: TriageResult, threshold: float) -> bool:
    confidence = result.confidence
    required = (
        (result.category, confidence.category),
        (result.priority, confidence.priority),
        (result.urgency, confidence.urgency),
        (result.impact, confidence.impact),
        (result.assignment_group, confidence.assignment_group),
        (result.proposed_short_description, confidence.proposed_short_description),
        (result.proposed_description, confidence.proposed_description),
    )
    return min(confidence.overall, confidence.is_actionable) >= threshold and all(
        (bool(value.strip()) if isinstance(value, str) else value is not None)
        and score >= threshold
        for value, score in required
    )


def decide(
    item: CanonicalItem,
    rules: RuleEvaluation,
    result: TriageResult | None,
    candidates: Sequence[Candidate],
    thresholds: Thresholds,
) -> PolicyDecision:
    if item.source is Source.SERVICENOW:
        return _review("servicenow_is_read_only")
    if has_critical_signal(item, rules):
        return _p1("deterministic_p1")
    matched = rules.matched
    if matched and matched.action is RuleAction.FORCE_REVIEW:
        return _review("force_review_rule")
    if matched and matched.action is RuleAction.SUPPRESS:
        return PolicyDecision(
            policy_action=Action.SUPPRESS, requires_review=False, reason="known_noise_rule"
        )
    if result is None:
        return _review("model_unavailable")
    if result.is_actionable == result.is_noise or result.needs_human_review:
        return _review("uncertain_or_conflicting_result")
    confidence = result.confidence
    if result.is_p1_candidate or result.priority == 1:
        if (
            result.is_p1_candidate
            and result.is_actionable
            and min(confidence.overall, confidence.is_p1_candidate) >= thresholds.create
        ):
            return _p1("model_p1")
        return _review("possible_p1")
    closed_ticket: str | None = None
    if result.duplicate_of is not None:
        matches = [ticket for ticket in candidates if ticket.ticket == result.duplicate_of]
        if len(matches) != 1 or matches[0].state is TicketState.UNKNOWN:
            return _review("duplicate_unverified")
        if not result.is_actionable or min(confidence.overall, confidence.duplicate_of) < (
            thresholds.duplicate
        ):
            return _review("duplicate_uncertain")
        if matches[0].state is TicketState.OPEN:
            if not (result.work_note and result.work_note.strip()) or (
                confidence.work_note < thresholds.duplicate
            ):
                return _review("work_note_uncertain")
            return PolicyDecision(
                policy_action=Action.WORK_NOTE,
                requires_review=False,
                reason="verified_open_duplicate",
                related_ticket=matches[0].ticket,
            )
        closed_ticket = matches[0].ticket
    if result.is_actionable:
        if not _create_ready(result, thresholds.create):
            return _review("incident_fields_uncertain")
        return PolicyDecision(
            policy_action=Action.CREATE,
            requires_review=False,
            reason="closed_duplicate_new_incident" if closed_ticket else "actionable",
            related_ticket=closed_ticket,
        )
    if (
        min(
            confidence.overall,
            confidence.is_noise,
            confidence.is_actionable,
            confidence.is_p1_candidate,
        )
        >= thresholds.suppress
    ):
        return PolicyDecision(
            policy_action=Action.SUPPRESS, requires_review=False, reason="confident_noise"
        )
    return _review("suppression_uncertain")


@dataclass(frozen=True, slots=True)
class RoutingPlan:
    send_review_email: bool = False
    servicenow_action: Action | None = None


def route(
    decision: PolicyDecision,
    recorded_mode: RunMode,
    current_mode: RunMode,
    *,
    approved: bool = False,
) -> RoutingPlan:
    """Plan effects only. The caller must validate approval against the exact payload and mode."""
    if RunMode.SHADOW in (recorded_mode, current_mode):
        return RoutingPlan()
    action = decision.policy_action
    writable = action in (Action.CREATE, Action.WORK_NOTE)
    assisted = RunMode.ASSISTED in (recorded_mode, current_mode)
    return RoutingPlan(
        send_review_email=not approved
        and (decision.requires_review or action is Action.REVIEW or (assisted and writable)),
        servicenow_action=action if writable and (approved or not assisted) else None,
    )
