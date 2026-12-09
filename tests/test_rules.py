from pathlib import Path

import pytest
from pydantic import ValidationError

from triage.models import CanonicalItem, Source
from triage.rules import RuleAction, RuleConfig, RuleEngine, RuleMatch, may_group


@pytest.fixture
def engine() -> RuleEngine:
    return RuleEngine.load(Path(__file__).resolve().parents[1] / "config/rules.yaml")


def test_precedence_and_auditable_hits(engine: RuleEngine, alert: CanonicalItem) -> None:
    item = alert.model_copy(
        update={
            "subject": "Synthetic healthcheck successful",
            "body_text": "Possible outage. PAYMENT outage!",
        }
    )
    evaluation = engine.evaluate(item)
    assert evaluation.version == "1.0.0"
    assert evaluation.matches == (
        RuleMatch("critical-service-unavailable", RuleAction.FORCE_P1),
        RuleMatch("potential-critical-impact", RuleAction.FORCE_REVIEW),
        RuleMatch("synthetic-monitor-benign", RuleAction.SUPPRESS),
    )
    assert evaluation.matched == evaluation.matches[0]
    assert not may_group(item, evaluation, 90)


def test_source_scope_and_word_boundaries(engine: RuleEngine, alert: CanonicalItem) -> None:
    csr = alert.model_copy(
        update={"source": Source.CSR, "subject": "Synthetic healthcheck successful"}
    )
    partial = alert.model_copy(update={"subject": "Prepayment outageable"})
    assert engine.evaluate(csr).matched is None
    assert engine.evaluate(partial).matched is None


@pytest.mark.parametrize(
    ("updates", "window", "allowed"),
    [
        ({}, 90, True),
        ({}, 0, False),
        ({"source": Source.CSR}, 90, False),
        ({"source": Source.SERVICENOW}, 90, False),
        ({"priority_hint": 1}, 90, False),
        ({"subject": "Possible outage"}, 90, False),
        ({"subject": "Checkout unavailable"}, 90, False),
        ({"oem_name": " "}, 90, False),
        ({"affected_job": " "}, 90, False),
        ({"error_signature": "INC000123 2026-01-01"}, 90, False),
    ],
)
def test_grouping_bypasses(
    engine: RuleEngine, alert: CanonicalItem, updates: dict[str, object], window: int, allowed: bool
) -> None:
    item = alert.model_copy(update=updates)
    assert may_group(item, engine.evaluate(item), window) is allowed


@pytest.mark.parametrize(
    ("rules", "error"),
    [
        (
            [
                {"id": "test", "action": "suppress", "sources": ["csr"], "phrases": ["noise"]},
            ],
            "scoped to alert_mailbox",
        ),
        (
            [
                {"id": "test", "action": "force_review", "sources": ["csr"], "phrases": ["!!!"]},
            ],
            "must contain at least one word",
        ),
        (
            [
                {"id": "test", "action": "force_review", "sources": ["csr"], "phrases": ["review"]},
            ]
            * 2,
            "must be unique",
        ),
    ],
)
def test_invalid_rules_fail_closed(rules: list[dict[str, object]], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        RuleConfig.model_validate({"version": "1.0.0", "rules": rules})
