from itertools import product
from math import nextafter

import pytest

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
from triage.policy import RoutingPlan, decide, route
from triage.rules import RuleAction, RuleEvaluation, RuleMatch
from triage.settings import Thresholds

NO_RULES = RuleEvaluation("test")


def test_servicenow_source_does_not_loop_into_incident_creation(alert: CanonicalItem) -> None:
    incident = alert.model_copy(update={"source": Source.SERVICENOW, "priority_hint": 1})
    decision = decide(incident, NO_RULES, None, (), Thresholds())
    assert decision.policy_action is Action.REVIEW
    assert decision.reason == "servicenow_is_read_only"


@pytest.mark.parametrize(
    ("rule", "action", "review"),
    [
        (RuleAction.FORCE_P1, Action.CREATE, True),
        (RuleAction.FORCE_REVIEW, Action.REVIEW, True),
        (RuleAction.SUPPRESS, Action.SUPPRESS, False),
    ],
)
def test_deterministic_policy_without_model(
    alert: CanonicalItem, rule: RuleAction, action: Action, review: bool
) -> None:
    result = decide(
        alert, RuleEvaluation("test", (RuleMatch("test_rule", rule),)), None, (), Thresholds()
    )
    assert result.policy_action is action
    assert result.requires_review is review
    assert result.forced_priority == (1 if action is Action.CREATE else None)


def test_p1_hint_overrides_noise_rule(alert: CanonicalItem) -> None:
    rule = RuleEvaluation("test", (RuleMatch("test_rule", RuleAction.SUPPRESS),))
    result = decide(alert.model_copy(update={"priority_hint": 1}), rule, None, (), Thresholds())
    assert result.policy_action is Action.CREATE
    assert result.requires_review


def test_missing_model_goes_to_review(alert: CanonicalItem) -> None:
    assert decide(alert, NO_RULES, None, (), Thresholds()) == PolicyDecision(
        policy_action=Action.REVIEW, requires_review=True, reason="model_unavailable"
    )


@pytest.mark.parametrize(
    ("changes", "confidence", "action", "reason"),
    [
        ({}, {}, Action.CREATE, "actionable"),
        ({"is_noise": True}, {}, Action.REVIEW, "uncertain_or_conflicting_result"),
        ({"is_actionable": False}, {}, Action.REVIEW, "uncertain_or_conflicting_result"),
        ({"needs_human_review": True}, {}, Action.REVIEW, "uncertain_or_conflicting_result"),
        ({"is_p1_candidate": True}, {}, Action.CREATE, "model_p1"),
        ({"is_p1_candidate": True}, {"is_p1_candidate": 0.60}, Action.REVIEW, "possible_p1"),
        ({"priority": 1}, {}, Action.REVIEW, "possible_p1"),
        ({"category": "   "}, {}, Action.REVIEW, "incident_fields_uncertain"),
        ({"urgency": None}, {}, Action.REVIEW, "incident_fields_uncertain"),
        ({}, {"assignment_group": 0.84}, Action.REVIEW, "incident_fields_uncertain"),
        ({}, {"is_actionable": 0.84}, Action.REVIEW, "incident_fields_uncertain"),
        ({"is_noise": True, "is_actionable": False}, {}, Action.SUPPRESS, "confident_noise"),
        (
            {"is_noise": True, "is_actionable": False},
            {"overall": 0.94},
            Action.REVIEW,
            "suppression_uncertain",
        ),
        (
            {"is_noise": True, "is_actionable": False},
            {"is_p1_candidate": 0.94},
            Action.REVIEW,
            "suppression_uncertain",
        ),
    ],
)
def test_model_policy(
    alert: CanonicalItem,
    valid_result: TriageResult,
    changes: dict[str, object],
    confidence: dict[str, float],
    action: Action,
    reason: str,
) -> None:
    result = valid_result.model_copy(
        update=changes | {"confidence": valid_result.confidence.model_copy(update=confidence)}
    )
    decision = decide(alert, NO_RULES, result, (), Thresholds())
    assert decision.policy_action is action
    assert decision.reason == reason
    assert decision.requires_review == (action is Action.REVIEW or reason == "model_p1")


@pytest.mark.parametrize(
    ("states", "changes", "confidence", "action", "reason"),
    [
        ((TicketState.OPEN,), {}, {}, Action.WORK_NOTE, "verified_open_duplicate"),
        ((TicketState.CLOSED,), {}, {}, Action.CREATE, "closed_duplicate_new_incident"),
        ((TicketState.UNKNOWN,), {}, {}, Action.REVIEW, "duplicate_unverified"),
        ((), {}, {}, Action.REVIEW, "duplicate_unverified"),
        ((TicketState.OPEN, TicketState.OPEN), {}, {}, Action.REVIEW, "duplicate_unverified"),
        (
            (TicketState.OPEN,),
            {"duplicate_of": "INC999"},
            {},
            Action.REVIEW,
            "duplicate_unverified",
        ),
        ((TicketState.OPEN,), {"work_note": None}, {}, Action.REVIEW, "work_note_uncertain"),
        ((TicketState.OPEN,), {"work_note": "   "}, {}, Action.REVIEW, "work_note_uncertain"),
        ((TicketState.OPEN,), {}, {"work_note": 0.70}, Action.REVIEW, "work_note_uncertain"),
        ((TicketState.OPEN,), {}, {"duplicate_of": 0.70}, Action.REVIEW, "duplicate_uncertain"),
        (
            (TicketState.OPEN,),
            {"is_actionable": False, "is_noise": True},
            {},
            Action.REVIEW,
            "duplicate_uncertain",
        ),
    ],
)
def test_duplicate_must_be_verified_and_safe(
    alert: CanonicalItem,
    valid_result: TriageResult,
    states: tuple[TicketState, ...],
    changes: dict[str, object],
    confidence: dict[str, float],
    action: Action,
    reason: str,
) -> None:
    result = valid_result.model_copy(
        update={
            "duplicate_of": "INC123",
            "work_note": "Another example job failure",
            "confidence": valid_result.confidence.model_copy(update=confidence),
        }
        | changes
    )
    candidates = [
        Candidate(ticket="INC123", state=state, score=12.0, subject="Load failed", body_text="")
        for state in states
    ]
    decision = decide(alert, NO_RULES, result, candidates, Thresholds())
    assert decision.policy_action is action
    assert decision.reason == reason
    assert decision.related_ticket == (
        "INC123" if action in (Action.CREATE, Action.WORK_NOTE) else None
    )


@pytest.mark.parametrize(
    ("recorded", "current", "approved"), list(product(RunMode, RunMode, [False, True]))
)
def test_p1_routing_with_approval_and_mode_changes(
    recorded: RunMode, current: RunMode, approved: bool
) -> None:
    p1 = PolicyDecision(policy_action=Action.CREATE, requires_review=True, reason="p1")
    plan = route(p1, recorded, current, approved=approved)
    if RunMode.SHADOW in (recorded, current):
        assert plan == RoutingPlan()
    else:
        assert plan.send_review_email is not approved
        if (recorded is RunMode.LIVE and current is RunMode.LIVE) or approved:
            assert plan.servicenow_action is Action.CREATE
        else:
            assert plan.servicenow_action is None


@pytest.mark.parametrize(
    ("action", "mode", "email", "write"),
    [
        (Action.SUPPRESS, RunMode.ASSISTED, False, None),
        (Action.SUPPRESS, RunMode.LIVE, False, None),
        (Action.REVIEW, RunMode.LIVE, True, None),
        (Action.CREATE, RunMode.ASSISTED, True, None),
        (Action.WORK_NOTE, RunMode.LIVE, False, Action.WORK_NOTE),
    ],
)
def test_regular_routing(action: Action, mode: RunMode, email: bool, write: Action | None) -> None:
    decision = PolicyDecision(policy_action=action, requires_review=False, reason="test")
    assert route(decision, mode, mode) == RoutingPlan(email, write)


_REQUIRED = (
    "category",
    "priority",
    "urgency",
    "impact",
    "assignment_group",
    "proposed_short_description",
    "proposed_description",
)


@pytest.mark.parametrize("field", ("overall", "is_actionable", *_REQUIRED))
def test_create_threshold_includes_exact_boundary_and_requires_every_critical_field(
    alert: CanonicalItem,
    valid_result: TriageResult,
    field: str,
) -> None:
    for confidence, action in ((0.85, Action.CREATE), (nextafter(0.85, 0), Action.REVIEW)):
        output = valid_result.model_copy(
            update={
                "confidence": valid_result.confidence.model_copy(update={field: confidence}),
            }
        )
        decision = decide(alert, NO_RULES, output, (), Thresholds())
        assert decision.policy_action is action
        assert decision.requires_review == (action is Action.REVIEW)


@pytest.mark.parametrize("field", _REQUIRED)
def test_missing_create_field_requires_review(
    alert: CanonicalItem,
    valid_result: TriageResult,
    field: str,
) -> None:
    output = valid_result.model_copy(update={field: None})
    decision = decide(alert, NO_RULES, output, (), Thresholds())
    assert decision == PolicyDecision(
        policy_action=Action.REVIEW, requires_review=True, reason="incident_fields_uncertain"
    )


@pytest.mark.parametrize("field", ["overall", "is_noise", "is_actionable", "is_p1_candidate"])
def test_noise_uses_stricter_threshold_even_when_base_is_met(
    alert: CanonicalItem,
    valid_result: TriageResult,
    field: str,
) -> None:
    noise = {"is_noise": True, "is_actionable": False}
    for confidence, action in (
        (0.95, Action.SUPPRESS),
        (nextafter(0.95, 0), Action.REVIEW),
        (0.85, Action.REVIEW),
    ):
        output = valid_result.model_copy(
            update=noise
            | {
                "confidence": valid_result.confidence.model_copy(update={field: confidence}),
            }
        )
        decision = decide(alert, NO_RULES, output, (), Thresholds())
        assert decision.policy_action is action
        assert decision.requires_review == (action is Action.REVIEW)


@pytest.mark.parametrize("field", ["overall", "duplicate_of", "work_note"])
def test_open_candidate_threshold_includes_exact_boundary_but_not_just_below(
    alert: CanonicalItem,
    valid_result: TriageResult,
    field: str,
) -> None:
    candidates = [
        Candidate(ticket="INC999", state=TicketState.OPEN, score=20, subject="Other", body_text=""),
        Candidate(ticket="INC123", state=TicketState.OPEN, score=10, subject="Match", body_text=""),
    ]
    for confidence, action in ((0.85, Action.WORK_NOTE), (nextafter(0.85, 0), Action.REVIEW)):
        output = valid_result.model_copy(
            update={
                "duplicate_of": "INC123",
                "work_note": "Failure still occurring",
                "confidence": valid_result.confidence.model_copy(update={field: confidence}),
            }
        )
        decision = decide(alert, NO_RULES, output, candidates, Thresholds())
        assert decision.policy_action is action
        assert decision.related_ticket == ("INC123" if action is Action.WORK_NOTE else None)


def test_model_p1_never_uses_duplicate_routing_and_requires_confident_actionable_evidence(
    alert: CanonicalItem,
    valid_result: TriageResult,
) -> None:
    for actionable, confidence, expected in (
        (True, 0.85, Action.CREATE),
        (True, nextafter(0.85, 0), Action.REVIEW),
        (False, 1.0, Action.REVIEW),
    ):
        output = valid_result.model_copy(
            update={
                "priority": 1,
                "is_p1_candidate": True,
                "is_actionable": actionable,
                "is_noise": not actionable,
                "duplicate_of": "INC123",
                "confidence": valid_result.confidence.model_copy(update={"overall": confidence}),
            }
        )
        decision = decide(alert, NO_RULES, output, (), Thresholds())
        assert decision.policy_action is expected
        assert decision.requires_review
        assert decision.forced_priority == (1 if expected is Action.CREATE else None)
        assert decision.related_ticket is None


def test_all_routes_follow_least_permissive_mode_and_density() -> None:
    for action, review, recorded, current, approved in product(
        Action, (False, True), RunMode, RunMode, (False, True)
    ):
        decision = PolicyDecision(policy_action=action, requires_review=review, reason="test")
        allowed = {recorded, current}
        writes = action in (Action.CREATE, Action.WORK_NOTE)
        expected = RoutingPlan(send_review_email=False, servicenow_action=None)
        if RunMode.SHADOW not in allowed:
            expected = RoutingPlan(
                send_review_email=not approved
                and (review or action is Action.REVIEW or (writes and RunMode.ASSISTED in allowed)),
                servicenow_action=action
                if writes and (approved or allowed == {RunMode.LIVE})
                else None,
            )
        assert route(decision, recorded, current, approved=approved) == expected


def test_duplicate_uses_equal_ticket_text_not_object_identity(
    alert: CanonicalItem,
    valid_result: TriageResult,
) -> None:
    target = "INC" + str(id(alert))
    result = valid_result.model_copy(update={"duplicate_of": target, "work_note": "Still failing"})
    ticket = target.encode().decode()
    assert ticket == target and ticket is not target
    candidate = Candidate(
        ticket=ticket, state=TicketState.OPEN, score=1.0, subject="load", body_text=""
    )
    assert decide(alert, NO_RULES, result, [candidate], Thresholds()) == PolicyDecision(
        policy_action=Action.WORK_NOTE,
        requires_review=False,
        reason="verified_open_duplicate",
        related_ticket=target,
    )


def test_routing_plan_has_safe_defaults_and_keyword_only_approval() -> None:
    import inspect
    from dataclasses import FrozenInstanceError

    plan = RoutingPlan()
    assert not plan.send_review_email and plan.servicenow_action is None
    assert not hasattr(plan, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(plan, "send_review_email", True)  # noqa: B010
    approved = inspect.signature(route).parameters["approved"]
    assert approved.kind is inspect.Parameter.KEYWORD_ONLY and approved.default is False
