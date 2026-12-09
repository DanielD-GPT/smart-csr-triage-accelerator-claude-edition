import asyncio
import base64
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest

from integrations.sqlite_state import SQLiteState
from jobs.console_metrics import aggregate_day
from reviewer_app.app import create_app
from triage.catalog import Filters
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode, TriageResult
from triage.records import DecisionRecord, ModelAudit
from triage.settings import Settings


def headers(tenant: UUID, user: UUID, group: UUID) -> dict[str, str]:
    principal = {
        "auth_typ": "aad",
        "claims": [
            {"typ": "oid", "val": str(user)},
            {"typ": "tid", "val": str(tenant)},
            {"typ": "groups", "val": str(group)},
        ],
    }
    return {
        "x-ms-client-principal": base64.b64encode(json.dumps(principal).encode()).decode(),
        "Origin": "https://testserver",
    }


def test_console_roles_raw_data_promotion_and_exports(
    tmp_path: Path, alert: CanonicalItem, valid_result: TriageResult
) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "test.sqlite3")
        await store.initialize()
        tenant, viewer, reviewer, admin, user = (uuid4() for _ in range(5))
        record = DecisionRecord(
            item=alert.model_copy(
                update={
                    "sender": "demo@example.invalid",
                    "subject": "=private-name",
                    "body_text": "private name and demo@example.invalid",
                }
            ),
            decision=PolicyDecision(
                policy_action=Action.WORK_NOTE,
                reason="similar",
                requires_review=True,
                related_ticket="INC1122",
            ),
            run_mode=RunMode.SHADOW,
            rules_version="test",
            rule_matched="match",
            reconciliation="potential_false_suppression",
            model=ModelAudit(
                output=valid_result,
                deployment="classifier",
                agent_version="4",
                prompt_version="p9",
                escalated=True,
                tokens_in=200,
            ),
            proposed_servicenow_payload={"number": "INC1122", "work_notes": "private work note"},
        )
        await store.insert(record)
        path = tmp_path / "raw-mock" / record.item.raw_ref.removeprefix("raw/")
        path.parent.mkdir(parents=True)
        path.write_text('{"synthetic":"private raw data"}', encoding="utf-8")
        config = Settings(
            _env_file=None,
            backend="azure",
            reviewer_tenant_id=tenant,
            reviewer_group_id=reviewer,
            console_viewer_group_id=viewer,
            console_admin_group_id=admin,
        )
        # A local archive is injected through a local process for download verification below.
        app = create_app(config, store)
        day = record.received_date
        item = str(record.item.item_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        ) as client:
            for group, landing in ((viewer, "/console"), (reviewer, "/review"), (admin, "/review")):
                scope = headers(tenant, user, group)
                assert (await client.get("/", headers=scope)).headers["location"] == landing
                home = await client.get("/console", headers=scope)
                assert home.status_code == 200 and ">SHADOW<" in home.text
                assert (">Reviewer App<" in home.text) is (group != viewer)
                for url in (
                    "/review",
                    "/review/recent",
                    f"/review/items/{item}",
                    "/review/api/test",
                ):
                    response = await client.get(url, headers=scope)
                    if group == viewer:
                        assert response.status_code == 403
                detail = await client.get(f"/console/items/{item}", headers=scope)
                assert "Would have: added work note to INC1122" in detail.text
                assert ("Review this item" in detail.text) is (group != viewer)
                assert ("private work note" in detail.text) is (group == admin)
                assert ("Download raw message" in detail.text) is (group == admin)
                assert "classifier" in detail.text
                payload = await client.get(f"/console/api/items/{item}", headers=scope)
                assert ("demo@example.invalid" in payload.text) is (group == admin)
                csv = await client.get("/console/items?ticket=inc1122&export=csv", headers=scope)
                assert item in csv.text
                assert ("'=private-name" in csv.text) is (group == admin)
                excel = await client.get("/console/items?ticket=INC1122&export=xlsx", headers=scope)
                with ZipFile(io.BytesIO(excel.content)) as archive:
                    sheet = archive.read("xl/worksheets/sheet1.xml").decode()
                    assert item in sheet and ("=private-name" in sheet) is (group == admin)
                if group != admin:
                    assert (
                        await client.get(f"/console/items/{item}/raw", headers=scope)
                    ).status_code == 403
                    assert (
                        await client.post(f"/console/feedback/{day}/{item}", headers=scope)
                    ).status_code == 403
            viewer_headers = headers(tenant, user, viewer)
            assert (
                await client.post(f"/review/items/{item}", headers=viewer_headers)
            ).status_code == 403
            review_headers = headers(tenant, user, reviewer)
            data = {"action": "suppress", "verdict": "correct", "reason": "test", "revision": "0"}
            assert (
                await client.post(
                    f"/review/items/{item}",
                    headers=review_headers,
                    data=data | {"authorize_write": "true"},
                )
            ).status_code == 403
            assert (
                await client.post(f"/review/items/{item}", headers=review_headers, data=data)
            ).status_code == 303
            assert item in (await client.get("/review/recent", headers=review_headers)).text
            candidates = [doc async for doc in store.docs("review_feedback")]
            assert {doc["candidate_type"] for doc in candidates} == {"rule", "example"}
            target = f"/console/feedback/{candidates[0]['received_date']}/{candidates[0]['id']}"
            admin_headers = headers(tenant, user, admin)
            assert (
                await client.post(
                    target, headers=admin_headers, data={"status": "approved", "reason": "manual"}
                )
            ).status_code == 303
            assert (
                await client.post(
                    target, headers=admin_headers, data={"status": "rejected", "reason": "second"}
                )
            ).status_code == 409
            events = [doc["event"] async for doc in store.docs("audit")]
            assert "review_correct" in events and "promotion_approved" in events
            assert any(str(event).startswith("view:") for event in events)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=create_app(
                    Settings(_env_file=None, local_console_role="admin", local_db=store.path), store
                )
            ),
            base_url="http://testserver",
        ) as local:
            raw = await local.get(f"/console/items/{item}/raw")
            assert raw.status_code == 200 and "attachment" in raw.headers["Content-Disposition"]
            assert raw.json()["synthetic"] == "private raw data"

    asyncio.run(verify())


def test_catalog_cursor_filters_and_nightly_histogram(tmp_path: Path, alert: CanonicalItem) -> None:
    async def verify() -> None:
        store = SQLiteState(tmp_path / "test.sqlite3")
        await store.initialize()
        values = []
        yesterday = datetime.now(UTC).date() - timedelta(days=1)
        for priority in (4, 1, 2):
            item = alert.model_copy(
                update={
                    "item_id": uuid4(),
                    "received_utc": datetime(
                        yesterday.year, yesterday.month, yesterday.day, 0, priority, tzinfo=UTC
                    ),
                }
            )
            saved = await store.insert(
                DecisionRecord(
                    item=item,
                    decision=PolicyDecision(
                        policy_action=Action.CREATE,
                        requires_review=True,
                        reason="synthetic",
                        forced_priority=priority,
                    ),
                    run_mode=RunMode.SHADOW,
                    rules_version="test",
                    rule_matched=None,
                    proposed_servicenow_payload={"category": "software", "priority": str(priority)},
                    latency_ms=priority * 100,
                )
            )
            values.append(saved)
        query = Filters.model_validate(
            {
                "review": "pending",
                "sort": "queue",
                "category": "software",
                "start": yesterday,
                "end": yesterday,
                "q": "create",
            }
        )
        first = await store.page(query, 1)
        assert first.items == [values[1]] and first.continuation
        second = await store.page(query, 2, first.continuation)
        assert len(second.items) == 2 and second.continuation is None
        with pytest.raises(ValueError, match="Invalid continuation"):
            await store.page(Filters(action=Action.SUPPRESS), 1, first.continuation)
        daily = await aggregate_day(store, yesterday)
        assert daily.p1 == 1 and daily.actions == {"create": 3}
        assert daily.percentile("alert_mailbox", 0.50) == "0.2 s"
        assert daily.percentile("alert_mailbox", 0.95) == "0.4 s"
        assert await store.load_doc("metrics", "operational", yesterday.isoformat())
        assert await store.page(Filters(p1=False, priority=4, mode=RunMode.SHADOW), 50)

    asyncio.run(verify())
