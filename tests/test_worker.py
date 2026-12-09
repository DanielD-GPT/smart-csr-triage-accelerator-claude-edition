import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from integrations.bus import SQLiteInbox
from integrations.search_indexer import MemoryIncidentIndex
from integrations.sqlite_state import SQLiteState
from triage.llm import FixtureClassifier
from triage.models import Action, CanonicalItem, Source, TriageResult
from triage.normalize import fingerprint
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.storage import StateConflict
from triage.worker import Worker, drive

ROOT = Path(__file__).resolve().parents[1]


def test_worker_groups_retries_and_persists_every_decision(
    tmp_path: Path, alert: CanonicalItem, valid_result: TriageResult
) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        inbox = SQLiteInbox(state)
        follower = alert.model_copy(
            update={
                "item_id": uuid4(),
                "received_utc": alert.received_utc + timedelta(seconds=30),
            }
        )
        p1 = alert.model_copy(
            update={
                "item_id": uuid4(),
                "received_utc": alert.received_utc + timedelta(seconds=40),
                "subject": "Payment outage",
            }
        )
        other = alert.model_copy(
            update={
                "item_id": uuid4(),
                "received_utc": alert.received_utc + timedelta(seconds=91),
            }
        )
        worker = Worker(
            Settings(_env_file=None),
            state,
            MemoryIncidentIndex(),
            FixtureClassifier({alert.item_id: valid_result, other.item_id: valid_result}),
            RuleEngine.load(ROOT / "config/rules.yaml"),
        )
        for item in (alert, follower, p1, other, alert):
            await inbox.publish(item)
        await drive(worker, inbox, once=True)
        records = {record.item.item_id: record async for record in state.records()}
        assert len(records) == 4
        lead = records[alert.item_id]
        assert lead.decision.policy_action is Action.CREATE
        assert lead.model.attempts == 1
        assert lead.proposed_servicenow_payload is not None
        assert records[follower.item_id].is_group_member
        assert records[follower.item_id].group_id == lead.group_id
        assert records[follower.item_id].model.attempts == 0
        assert records[other.item_id].group_id == other.item_id
        assert records[p1.item_id].group_id is None
        assert records[p1.item_id].decision.forced_priority == 1
        assert await worker.process(alert) == lead
        assert len([r async for r in state.records(group_id=lead.group_id)]) == 2
        revised = await state.update(lead.revised(mail_state="sent"))
        with pytest.raises(StateConflict):
            await state.update(lead.revised(mail_state="other"))
        assert revised.revision == 1

    asyncio.run(run())


def test_worker_quarantines_invalid_and_retries_five_times(
    tmp_path: Path, alert: CanonicalItem, valid_result: TriageResult
) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        inbox = SQLiteInbox(state)
        worker = Worker(
            Settings(_env_file=None),
            state,
            MemoryIncidentIndex(),
            FixtureClassifier({alert.item_id: valid_result}),
            RuleEngine.load(ROOT / "config/rules.yaml"),
        )
        bad = alert.model_copy(
            update={"item_id": uuid4(), "fingerprint": "b" * 64, "session_id": "b" * 64}
        )
        await inbox.publish(bad)
        await drive(worker, inbox, once=True)
        day = alert.received_utc.date().isoformat()
        await worker.process(alert)
        conflicting = alert.model_copy(update={"body_text": "conflicting body"})
        await inbox.publish(conflicting)
        await drive(worker, inbox, once=True)
        status = await state.run(
            lambda db: db.execute(
                "SELECT status,attempts FROM inbox WHERE id=?", (str(alert.item_id),)
            ).fetchone()
        )
        assert status == ("dead_letter", 5)
        assert await state.get(bad.item_id, day) is None
        assert (
            await state.run(
                lambda db: db.execute(
                    "SELECT status,attempts FROM inbox WHERE id=?", (str(bad.item_id),)
                ).fetchone()
            )
        ) == ("dead_letter", 1)

    asyncio.run(run())


def test_csr_bypasses_group_with_no_model_match(tmp_path: Path, alert: CanonicalItem) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        csr_fp = fingerprint(
            oem_name=alert.oem_name,
            affected_job=alert.affected_job,
            error_signature=alert.error_signature,
            source=Source.CSR,
        )
        csr = alert.model_copy(
            update={"source": Source.CSR, "fingerprint": csr_fp, "session_id": csr_fp}
        )
        worker = Worker(
            Settings(_env_file=None),
            state,
            MemoryIncidentIndex(),
            FixtureClassifier({}),
            RuleEngine.load(ROOT / "config/rules.yaml"),
        )
        decision = await worker.process(csr)
        assert decision.decision.policy_action is Action.REVIEW
        assert decision.group_id is None

    asyncio.run(run())
