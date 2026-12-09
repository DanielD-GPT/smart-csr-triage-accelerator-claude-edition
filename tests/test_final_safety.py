import asyncio
import json
import logging
from datetime import timedelta
from pathlib import Path

import pytest

from integrations.servicenow import Incident
from integrations.servicenow_write import Mapping
from integrations.sqlite_state import SQLiteState
from jobs.reconciliation import reconcile
from jobs.run_worker import run
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode, TicketState
from triage.records import DecisionRecord
from triage.settings import Settings
from triage.telemetry import EventFormatter

ROOT = Path(__file__).resolve().parents[1]


def test_azure_worker_cannot_use_fixture_classifier() -> None:
    with pytest.raises(ValueError, match="only supported by the local worker"):
        asyncio.run(run(Settings(_env_file=None, backend="azure", llm_mode="fake"), once=True))


def test_console_event_redacts_contact_details() -> None:
    message = "Synthetic contact jane@example.invalid 212-555-0101"
    record = logging.LogRecord("triage", logging.INFO, __file__, 1, message, (), None)
    parsed = json.loads(EventFormatter().format(record))
    assert parsed["event"] == "Synthetic contact [email] [phone]"


def test_reconciliation_audits_and_reports_false_suppression(
    tmp_path: Path, alert: CanonicalItem, caplog: pytest.LogCaptureFixture
) -> None:
    async def verify() -> None:
        state = SQLiteState(tmp_path / "reconcile.sqlite3")
        await state.initialize()
        stored = await state.insert(
            DecisionRecord(
                item=alert,
                decision=PolicyDecision(
                    policy_action=Action.SUPPRESS, requires_review=False, reason="synthetic test"
                ),
                run_mode=RunMode.SHADOW,
                rules_version="test",
                rule_matched=None,
            )
        )
        stamp = alert.received_utc + timedelta(minutes=5)
        incident = Incident(
            sys_id="1" * 32,
            number="INC00201",
            state=TicketState.OPEN,
            subject=alert.subject,
            body_text=alert.body_text,
            oem=alert.oem_name,
            job=alert.affected_job,
            updated_at=stamp,
            created_at=stamp,
            closed_at=None,
        )
        summary = await reconcile(
            state,
            alert.received_utc.date(),
            [incident],
            Mapping.load(ROOT / "config/servicenow_mapping.yaml"),
        )
        assert summary == {"potential_false_suppression": 1}
        record = await state.get(alert.item_id, stored.received_date)
        assert record is not None
        assert record.reconciliation == "potential_false_suppression"
        assert record.actual_ticket == "INC00201"
        assert "triage_false_suppression" in caplog.text

    asyncio.run(verify())
