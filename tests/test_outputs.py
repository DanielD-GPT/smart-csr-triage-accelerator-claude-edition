import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from integrations.mock_servicenow import create_app
from integrations.search_indexer import MemoryIncidentIndex
from integrations.servicenow import ServiceNowClient
from integrations.servicenow_write import Mapping, ServiceNowWriter
from integrations.sqlite_state import SQLiteState
from triage.llm import FixtureClassifier
from triage.models import CanonicalItem, RunMode, TriageResult
from triage.records import DecisionRecord, Review
from triage.router import EffectError, EffectRouter
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.worker import Worker

ROOT = Path(__file__).resolve().parents[1]


class Mailbox:
    def __init__(self) -> None:
        self.sent: list[DecisionRecord] = []

    async def notify(self, record: DecisionRecord) -> None:
        self.sent.append(record)


@pytest.mark.parametrize("mode", list(RunMode))
def test_write_and_review_side_effects_follow_mode(
    tmp_path: Path, alert: CanonicalItem, valid_result: TriageResult, mode: RunMode
) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        rows: list[dict[str, str]] = []
        transport = httpx.ASGITransport(app=create_app(rows))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://mock-servicenow"
        ) as http:
            settings = Settings(_env_file=None, run_mode=mode)
            writer = ServiceNowWriter(
                ServiceNowClient(http, settings),
                Mapping.load(ROOT / "config/servicenow_mapping.yaml"),
            )
            mail = Mailbox()
            router = EffectRouter(state, mode, writer, mail)
            worker = Worker(
                settings,
                state,
                MemoryIncidentIndex(),
                FixtureClassifier({alert.item_id: valid_result}),
                RuleEngine.load(ROOT / "config/rules.yaml"),
                router,
            )
            result = await worker.process(alert)
            if mode is RunMode.SHADOW:
                await EffectRouter(state, RunMode.LIVE, writer, mail).execute(result)
                assert rows == [] and mail.sent == []
            elif mode is RunMode.ASSISTED:
                assert rows == [] and len(mail.sent) == 1
                approved = await state.update(
                    result.revised(
                        review=Review(
                            reviewer="test-reviewer",
                            reviewed_at=datetime.now(UTC),
                            reason="verified",
                            approved=True,
                        )
                    )
                )
                assert (await router.execute(approved)).write_state == "sent"
            else:
                assert result.write_state == "sent"
            replay = await worker.process(alert)
            if mode is not RunMode.SHADOW:
                assert len(rows) == 1
                assert replay.proposed_servicenow_payload is not None
                assert (
                    await writer.create(replay.proposed_servicenow_payload, str(alert.item_id))
                    == rows[0]["number"]
                )
                assert len(rows) == 1
                member = result.model_copy(update={"is_group_member": True})
                await router.flush(replay, [member], alert.received_utc + timedelta(minutes=5))
                updated = await state.get(alert.item_id, replay.received_date)
                assert updated is not None
                await router.flush(updated, [member], alert.received_utc + timedelta(minutes=6))
                assert rows[0]["work_notes"].count("1 additional alerts") == 1
                rows[0]["state"] = "7"
                with pytest.raises(EffectError, match="verified open"):
                    await writer.note(rows[0]["number"], "Do not touch closed tickets")

    asyncio.run(run())
