import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import HttpUrl, ValidationError

from integrations.search_indexer import MemoryIncidentIndex
from integrations.servicenow import Incident
from integrations.sqlite_state import SQLiteState
from triage import foundry, telemetry
from triage.catalog import Filters, cursor_decode, cursor_encode
from triage.llm import FixtureClassifier, ModelReply, ModelStage, classify_item
from triage.models import (
    Action,
    Candidate,
    CanonicalItem,
    PolicyDecision,
    RunMode,
    TicketState,
    TriageResult,
)
from triage.records import DecisionRecord, Group, Review
from triage.router import EffectError, EffectRouter
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.storage import StateConflict
from triage.worker import Worker, drive

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("state", [TicketState.OPEN, TicketState.CLOSED])
def test_worker_routes_exact_duplicate_without_overwriting_candidate(
    tmp_path: Path,
    alert: CanonicalItem,
    valid_result: TriageResult,
    state: TicketState,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "decisions.sqlite3")
        await store.initialize()
        search = MemoryIncidentIndex()
        await search.upsert(
            [
                Incident(
                    sys_id="1" * 32,
                    number="INC100",
                    subject=alert.subject,
                    body_text=alert.body_text,
                    state=state,
                    oem=alert.oem_name,
                    job=alert.affected_job,
                    updated_at=alert.received_utc,
                    closed_at=None,
                )
            ]
        )
        output = valid_result.model_copy(
            update={"duplicate_of": "INC100", "work_note": "Still failing"}
        )
        worker = Worker(
            Settings(_env_file=None),
            store,
            search,
            FixtureClassifier({alert.item_id: output}),
            RuleEngine.load(ROOT / "config/rules.yaml"),
        )
        record = await worker.process(alert)
        assert record.decision.related_ticket == "INC100"
        assert record.proposed_servicenow_payload is not None
        if state is TicketState.OPEN:
            assert record.decision.policy_action is Action.WORK_NOTE
            assert record.proposed_servicenow_payload == {
                "number": "INC100",
                "work_notes": "Still failing",
            }
        else:
            assert record.decision.policy_action is Action.CREATE
            assert record.proposed_servicenow_payload["description"].startswith(
                "Related closed incident: INC100"
            )
            assert "number" not in record.proposed_servicenow_payload

    asyncio.run(verify())


def test_malformed_model_is_retried_once_and_review_decision_is_idempotent(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "invalid.sqlite3")
        await store.initialize()
        classifier = Mock(classify=AsyncMock(return_value=ModelReply("not valid json")))
        writer, mailer = Mock(create=AsyncMock(), note=AsyncMock()), Mock(notify=AsyncMock())
        router = EffectRouter(store, RunMode.LIVE, writer, mailer)
        worker = Worker(
            Settings(_env_file=None),
            store,
            MemoryIncidentIndex(),
            classifier,
            RuleEngine.load(ROOT / "config/rules.yaml"),
            router,
        )
        first = await worker.process(alert)
        assert first.decision.policy_action is Action.REVIEW and first.decision.requires_review
        assert first.model.failure == "invalid_model_output" and first.model.attempts == 2
        assert [call.args[1] for call in classifier.classify.await_args_list] == [
            ModelStage.PRIMARY
        ] * 2
        assert await worker.process(alert) == first
        assert classifier.classify.await_count == 2
        writer.create.assert_not_awaited()
        writer.note.assert_not_awaited()
        mailer.notify.assert_not_awaited()

    asyncio.run(verify())


def test_replay_retains_uncertain_mail_and_note_without_repeating_either(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "effects.sqlite3")
        await store.initialize()
        decision = DecisionRecord(
            item=alert,
            decision=PolicyDecision(
                policy_action=Action.WORK_NOTE,
                requires_review=True,
                reason="verified_open_duplicate",
                related_ticket="INC100",
            ),
            run_mode=RunMode.LIVE,
            rules_version="test",
            rule_matched=None,
            proposed_servicenow_payload={"number": "INC100", "work_notes": "Still failing"},
        )
        stored = await store.insert(decision)
        writer = Mock(note=AsyncMock(side_effect=EffectError("unknown acknowledgment")))
        mailer = Mock(notify=AsyncMock(side_effect=EffectError("unknown acknowledgment")))
        router = EffectRouter(store, RunMode.LIVE, writer, mailer)
        result = await router.execute(stored)
        assert result.mail_state == result.write_state == "uncertain"
        assert result.revision == 4 and result.servicenow_ticket is None
        assert await router.execute(result) == result
        writer.note.assert_awaited_once_with("INC100", "Still failing")
        mailer.notify.assert_awaited_once()
        rejected = decision.revised(
            review=Review(
                approved=False,
                reviewer="fixture",
                reason="declined",
                reviewed_at=alert.received_utc,
            )
        )
        assert await router.execute(rejected) == rejected

    asyncio.run(verify())


def test_router_reports_missing_adapters_instead_of_claiming_effect(
    tmp_path: Path, alert: CanonicalItem
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "effects.sqlite3")
        await store.initialize()
        record = await store.insert(
            DecisionRecord(
                item=alert,
                decision=PolicyDecision(
                    policy_action=Action.CREATE, requires_review=True, reason="fixture"
                ),
                run_mode=RunMode.LIVE,
                rules_version="test",
                rule_matched=None,
            )
        )
        router = EffectRouter(store, RunMode.LIVE, None, None)
        with pytest.raises(ValueError, match="mailer is required"):
            await router.execute(record)
        unnotified = record.model_copy(update={"mail_state": "sent"})
        with pytest.raises(ValueError, match="requires a writer"):
            await router.execute(unnotified)
        assert await store.find(alert.item_id) == record

    asyncio.run(verify())


def test_group_leader_must_exist_before_a_follower_is_committed(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "groups.sqlite3")
        await store.initialize()
        group = Group(
            fingerprint=alert.fingerprint,
            leader=uuid4(),
            received_date=alert.received_utc.date().isoformat(),
            opened_at=alert.received_utc,
            expires_at=alert.received_utc + timedelta(minutes=2),
            ttl=120,
        )
        await store.open_group(group, None)
        worker = Worker(
            Settings(_env_file=None),
            store,
            MemoryIncidentIndex(),
            FixtureClassifier({}),
            RuleEngine.load(ROOT / "config/rules.yaml"),
        )
        with pytest.raises(StateConflict, match="leader has not committed"):
            await worker.process(alert)
        assert await store.find(alert.item_id) is None
        sleeps = AsyncMock(side_effect=asyncio.CancelledError)
        consumer = Mock(receive=AsyncMock(return_value=None), settle=AsyncMock())
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(asyncio, "sleep", sleeps)
            with pytest.raises(asyncio.CancelledError):
                await drive(worker, consumer)
        sleeps.assert_awaited_once()
        consumer.settle.assert_not_awaited()

    asyncio.run(verify())


def test_escalation_considers_candidate_ambiguity_and_invalid_escalation(
    alert: CanonicalItem, valid_result: TriageResult
) -> None:
    candidate = Candidate(
        ticket="INC100", state=TicketState.OPEN, score=1, subject="load", body_text=""
    )
    primary = valid_result.model_copy(
        update={"confidence": valid_result.confidence.model_copy(update={"duplicate_of": 0.1})}
    )
    classifier = Mock(
        classify=AsyncMock(
            side_effect=[ModelReply(primary.model_dump_json()), ModelReply("{}"), ModelReply("{}")]
        )
    )
    outcome = asyncio.run(classify_item(alert, [candidate], classifier, Settings(_env_file=None)))
    assert outcome.result is None and outcome.failure == "invalid_escalation_output"
    assert outcome.escalated and outcome.attempts == 3


def test_foundry_incomplete_and_missing_escalation_fail_without_returning_partial_output(
    alert: CanonicalItem,
) -> None:
    from triage.llm import ModelCallError, ModelRequest

    pin = foundry.AgentPin(
        name="primary",
        version="1",
        prompt_revision="0" * 64,
        deployment="deployment",
        agent_id="primary:1",
    )
    client = Mock(responses=Mock(create=AsyncMock(return_value=Mock(status="incomplete"))))
    classifier = foundry.FoundryClassifier(client, foundry.AgentPins(primary=pin, escalation=None))
    request = ModelRequest(alert.item_id, "synthetic input")
    with pytest.raises(ModelCallError, match="escalation_not_configured"):
        asyncio.run(classifier.classify(request, ModelStage.ESCALATION))
    client.responses.create.assert_not_awaited()
    with pytest.raises(ModelCallError, match="foundry_response_incomplete"):
        asyncio.run(classifier.classify(request, ModelStage.PRIMARY))


def test_rejects_reversed_filters_and_credentials_in_azure_urls() -> None:
    with pytest.raises(ValidationError, match="Invalid date range"):
        Filters.model_validate({"start": "2026-02-01", "end": "2026-01-01"})
    with pytest.raises(ValidationError, match="Invalid confidence range"):
        Filters(min_confidence=0.8, max_confidence=0.7)
    with pytest.raises(ValidationError, match="must use HTTPS"):
        Settings(_env_file=None, search_endpoint=HttpUrl("http://example.invalid"))
    assert cursor_decode(Filters(), None) is None
    assert cursor_decode(Filters(), cursor_encode(Filters(), "day")) == "day"
    with pytest.raises(ValueError, match="Invalid continuation"):
        cursor_decode(Filters(), "a" * 1025)


def test_cloud_telemetry_needs_managed_identity_and_disables_auto_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    export = Mock()
    monkeypatch.setattr(telemetry, "configure_azure_monitor", export)
    monkeypatch.setattr(telemetry, "ManagedIdentityCredential", Mock(return_value=object()))
    with pytest.raises(ValueError, match="managed identity client ID"):
        telemetry.configure("quality-test", "example-connection", None)
    telemetry.configure("quality-test", "example-connection", "example-client")
    args = export.call_args.kwargs
    assert args["enable_live_metrics"] is False
    assert args["disable_offline_storage"] is True
    assert args["instrumentation_options"]["httpx"] == {"enabled": False}
