import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from integrations.runtime import open_inbox, open_state
from integrations.servicenow import Incident
from integrations.servicenow_write import Mapping
from integrations.sqlite_state import SQLiteState
from jobs import flush_groups, intake_api, reconciliation, run_worker, seed_console, servicenow_sync
from jobs.console_metrics import DailyMetrics, VerifiedEvidence, assess_day, dashboard_evidence
from jobs.evaluation import Criteria, Metric
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode, TicketState
from triage.records import DecisionRecord, Review
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def _record(alert: CanonicalItem, action: Action, **changes: object) -> DecisionRecord:
    record = DecisionRecord(
        item=alert,
        decision=PolicyDecision(
            policy_action=action,
            requires_review=action is Action.REVIEW,
            related_ticket="INC100" if action is Action.WORK_NOTE else None,
            reason="synthetic",
        ),
        run_mode=RunMode.SHADOW,
        rules_version="test",
        rule_matched=None,
        proposed_servicenow_payload={
            "category": "application",
            "priority": "3",
            "subcategory": "batch",
            "assignment_group": "application_support",
            "short_description": "Demo",
            "description": "More evidence",
            "urgency": "2",
            "impact": "3",
        }
        if action is Action.CREATE
        else None,
    )
    return record.model_copy(update=changes)


@pytest.mark.parametrize(
    ("action", "variation", "expected"),
    [
        (Action.CREATE, "match", "matched"),
        (Action.CREATE, "wrong_fields", "field_mismatch"),
        (Action.CREATE, "bad_mapping", "matched_mapping_unverified"),
        (Action.CREATE, "none", "proposed_create_without_match"),
        (Action.CREATE, "no_created_at", "proposed_create_without_match"),
        (Action.CREATE, "too_late", "proposed_create_without_match"),
        (Action.CREATE, "wrong_oem", "proposed_create_without_match"),
        (Action.CREATE, "dissimilar", "proposed_create_without_match"),
        (Action.CREATE, "tie", "ambiguous_match"),
        (Action.WORK_NOTE, "match", "possible_duplicate_requires_confirmation"),
        (Action.WORK_NOTE, "wrong_number", "unverified"),
        (Action.WORK_NOTE, "old_update", "unverified"),
        (Action.SUPPRESS, "match", "potential_false_suppression"),
        (Action.REVIEW, "match", "matched_requires_review"),
        (Action.REVIEW, "no_oem", "missing_matching_metadata"),
        (Action.REVIEW, "prior_work_note", "unverified"),
    ],
)
def test_reconciliation_compares_evidence_not_just_number(
    alert: CanonicalItem,
    action: Action,
    variation: str,
    expected: str,
) -> None:
    mapping = Mapping.load(ROOT / "config/servicenow_mapping.yaml")
    record = _record(alert, action)
    if variation == "bad_mapping":
        record = record.model_copy(update={"proposed_servicenow_payload": {"priority": "9"}})
    if variation == "no_oem":
        record = record.model_copy(update={"item": alert.model_copy(update={"oem_name": ""})})
    if variation == "prior_work_note":
        record = record.model_copy(
            update={
                "review": Review(
                    reviewer="reviewer",
                    reviewed_at=alert.received_utc,
                    approved=True,
                    reason="fixture",
                    prior_action=Action.WORK_NOTE,
                )
            }
        )
    incident = Incident(
        sys_id="1" * 32,
        number="INC100",
        subject=alert.subject,
        body_text=alert.body_text,
        oem=alert.oem_name,
        job=alert.affected_job,
        state=TicketState.OPEN,
        created_at=alert.received_utc,
        closed_at=None,
        updated_at=alert.received_utc,
        category=mapping.category["application"],
        priority="3",
        assignment_group=mapping.assignment_group["application_support"],
    )
    changes: dict[str, dict[str, object]] = {
        "wrong_fields": {"priority": "4"},
        "no_created_at": {"created_at": None},
        "too_late": {"created_at": alert.received_utc + timedelta(days=2)},
        "wrong_oem": {"oem": "another-oem"},
        "dissimilar": {"subject": "irrelevant", "body_text": ""},
        "wrong_number": {"number": "INC200"},
        "old_update": {"updated_at": alert.received_utc - timedelta(hours=1)},
    }
    history = (
        [] if variation == "none" else [incident.model_copy(update=changes.get(variation, {}))]
    )
    if variation == "tie":
        history.append(incident.model_copy(update={"number": "INC300"}))
    result = reconciliation.compare(record, history, mapping)
    assert result.reconciliation == expected
    assert result.revision == record.revision + 1
    assert result.actual_ticket == (
        "INC100"
        if expected
        in {
            "matched",
            "field_mismatch",
            "matched_mapping_unverified",
            "possible_duplicate_requires_confirmation",
            "potential_false_suppression",
            "matched_requires_review",
        }
        else None
    )


def test_reconciliation_job_is_idempotent_and_rolls_up_non_shadow_decisions(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "decisions.sqlite3")
        await store.initialize()
        records = [
            _record(alert, Action.CREATE),
            _record(
                alert.model_copy(update={"item_id": uuid4()}), Action.REVIEW, run_mode=RunMode.LIVE
            ),
            _record(
                alert.model_copy(update={"item_id": uuid4()}), Action.SUPPRESS, is_group_member=True
            ),
        ]
        for record in records:
            await store.insert(record)
        day = alert.received_utc.date()
        mapping = Mapping.load(ROOT / "config/servicenow_mapping.yaml")
        for _ in range(2):
            summary = await reconciliation.reconcile(store, day, [], mapping)
            assert summary == {"proposed_create_without_match": 1}
        assert (r := await store.get(alert.item_id, day.isoformat())) and r.revision == 1
        metric = DailyMetrics.model_validate(
            await store.load_doc("metrics", "operational", day.isoformat())
        )
        assert sum(metric.actions.values()) == 3 and metric.duplicates == 1

    asyncio.run(verify())


def test_reconciliation_entrypoint_reports_only_a_complete_past_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        out = tmp_path / "nightly.json"
        day = date(2026, 10, 12)
        interval = []

        class Feed:
            async def pages(self, start: datetime, end: datetime) -> AsyncIterator[list[Incident]]:
                interval.append((start, end))
                yield []

        @asynccontextmanager
        async def open_feed(_: Settings) -> AsyncIterator[Feed]:
            yield Feed()

        monkeypatch.setattr(reconciliation, "open_servicenow", open_feed)
        monkeypatch.setenv("LOCAL_DB", str(tmp_path / "job.sqlite3"))
        monkeypatch.setattr(
            sys, "argv", ["reconciliation", "--date", day.isoformat(), "--out", str(out)]
        )
        await reconciliation.main()
        report = json.loads(out.read_bytes())
        assert report["day"] == day.isoformat() and report["human_verified"] is False
        assert interval[0][1] - interval[0][0] == timedelta(days=2, minutes=5)
        monkeypatch.setattr(
            sys, "argv", ["reconciliation", "--date", datetime.now(UTC).date().isoformat()]
        )
        with pytest.raises(SystemExit) as failure:
            await reconciliation.main()
        assert failure.value.code == 2 and len(interval) == 1

    asyncio.run(verify())


def test_group_flush_respects_expiry_and_ignores_pending_or_member_records(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "groups.sqlite3")
        await store.initialize()
        now = alert.received_utc + timedelta(minutes=5)
        leader = _record(
            alert,
            Action.CREATE,
            group_id=alert.item_id,
            group_expires_at=now - timedelta(minutes=2),
            servicenow_ticket="INC100",
        )
        member = _record(
            alert.model_copy(update={"item_id": uuid4()}),
            Action.SUPPRESS,
            group_id=alert.item_id,
            is_group_member=True,
        )
        early = _record(
            alert.model_copy(update={"item_id": uuid4()}),
            Action.CREATE,
            group_id=uuid4(),
            group_expires_at=now,
            servicenow_ticket="INC200",
        )
        for record in (
            leader,
            early,
            member,
            _record(alert.model_copy(update={"item_id": uuid4()}), Action.REVIEW),
        ):
            await store.insert(record)
        router = Mock(flush=AsyncMock())
        await flush_groups.flush(store, router, now)
        router.flush.assert_awaited_once()
        routed_leader, evidence, when = router.flush.await_args.args
        assert routed_leader == leader and set(r.item.item_id for r in evidence) == {
            leader.item.item_id,
            member.item.item_id,
        }
        assert when == now

    asyncio.run(verify())


def test_seed_and_run_worker_use_real_sqlite_publisher_and_no_real_external_effect(
    tmp_path: Path,
    alert: CanonicalItem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        db = tmp_path / "fixture.sqlite3"
        monkeypatch.setenv("LOCAL_DB", str(db))
        await seed_console.main()
        settings = Settings(_env_file=None, local_db=db)
        async with open_inbox(settings) as inbox:
            await inbox.publish(alert)
        await run_worker.run(settings, once=True)
        async with open_state(settings) as store:
            record = await store.get(alert.item_id, alert.received_utc.date().isoformat())
            assert record and record.model.output and record.model.attempts == 1
            assert record.write_state == record.mail_state == "pending"
            assert record.servicenow_ticket is None
            sample_days = [doc async for doc in store.docs("metrics")]
            assert len(sample_days) == 7
        monkeypatch.setenv("RUN_MODE", "live")
        with pytest.raises(SystemExit, match="local shadow"):
            await seed_console.main()

    asyncio.run(verify())


def test_verified_gate_reports_missing_evidence_and_respects_signed_failure(tmp_path: Path) -> None:
    async def verify() -> None:
        day = date(2026, 10, 12)
        store = SQLiteState(tmp_path / "evidence.sqlite3")
        await store.initialize()
        criteria = Criteria.load(ROOT / "config/success_criteria.yaml").model_copy(
            update={"consecutive_days": 2}
        )
        good = VerifiedEvidence(
            validation_day=day,
            human_verified=True,
            false_suppressions=0,
            metrics={
                key: Metric(value=0.01 if key == "review_rate" else 1.0, count=10)
                for key in (
                    "p1_recall",
                    "suppression_precision",
                    "actionable_recall",
                    "duplicate_precision",
                    "duplicate_recall",
                    "category_accuracy",
                    "priority_accuracy",
                    "assignment_group_accuracy",
                    "review_rate",
                    "p95_p1",
                    "p95_csr",
                    "p95_alert",
                )
            },
        )
        assert not assess_day(good, criteria, day)
        await store.save_doc(
            "metrics",
            {"id": "verified", "received_date": day.isoformat(), **good.model_dump(mode="json")},
        )
        latest, gaps = await dashboard_evidence(store, criteria, day)
        assert latest == good and len(gaps) == 1 and "unavailable" in gaps[0]
        assert assess_day(good.model_copy(update={"false_suppressions": 1}), criteria, day)

    asyncio.run(verify())


def test_intake_lifespan_starts_local_queue_and_enforces_request_size(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    settings = Settings(_env_file=None, local_db=tmp_path / "intake.sqlite3")
    app = intake_api.create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        result = client.post(
            "/intake",
            json={
                "source": "csr",
                "source_id": "test row",
                "received_at": alert.received_utc.isoformat(),
                "subject": "sample",
                "body": "sample",
            },
        )
        assert result.status_code == 202
        assert (tmp_path / "raw-mock" / "csr" / f"{result.json()['item_id']}.json").exists()
        assert client.post("/intake", content=b"a" * 400_001).status_code == 413
    with TestClient(app, base_url="http://not-local.example.invalid") as client:
        assert client.post("/intake", content=b"").status_code == 403


def test_sync_cli_requires_data_window_and_passes_configured_window(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def verify() -> None:
        monkeypatch.setenv("SERVICENOW_SYNC_HOURS", "1")
        monkeypatch.setenv("DUPLICATE_WINDOW_HOURS", "2")
        with pytest.raises(ValueError, match="must cover"):
            await servicenow_sync.main()
        monkeypatch.setenv("SERVICENOW_SYNC_HOURS", "4")

        @asynccontextmanager
        async def ready(_: Settings) -> AsyncIterator[Mock]:
            yield Mock()

        sync = AsyncMock(return_value=6)
        monkeypatch.setattr(servicenow_sync, "open_servicenow", ready)
        monkeypatch.setattr(servicenow_sync, "open_search_index", ready)
        monkeypatch.setattr(servicenow_sync, "sync", sync)
        await servicenow_sync.main()
        assert sync.await_args is not None and sync.await_args.kwargs["hours"] == 4
        assert json.loads(capsys.readouterr().out)["incidents"] == 6

    asyncio.run(verify())
