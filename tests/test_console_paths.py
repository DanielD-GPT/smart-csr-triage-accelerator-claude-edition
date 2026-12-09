import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_console import headers as group_headers

from integrations.sqlite_state import SQLiteState
from jobs.seed_console import main as seed
from reviewer_app.app import create_app
from triage.models import CanonicalItem, RunMode
from triage.settings import Settings


def test_seeded_console_pages_preserve_filters_groups_exports_and_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "demo.sqlite3"
    monkeypatch.setenv("LOCAL_DB", str(db))
    asyncio.run(seed())
    settings = Settings(_env_file=None, local_db=db, console_input_cost_per_1k=1.5)
    with TestClient(create_app(settings)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        dashboard = client.get("/console?grain=week")
        for title in ("Volume trend", "p50 latency", "Go-live gate: Not ready", "Estimated USD"):
            assert title in dashboard.text
        assert "Input tokens,2240" in client.get("/console?export=csv").text
        response = client.get("/console/reconciliation?outcome=false_suppression&export=csv")
        assert response.text.count("potential_false_suppression") == 1
        records = client.get("/console/api/items?p1=true").json()["items"]
        assert len(records) == 7
        leader = records[0]["item_id"]
        burst = client.get("/console/bursts?source=alert_mailbox")
        assert "Items" in burst.text and leader in burst.text
        assert "Would have: created incident" in burst.text
        assert "First (UTC)" in client.get("/console/bursts?export=csv").text
        assert "Before review" not in client.get(f"/console/items/{leader}").text
        assert "window_expires" not in client.get(f"/console/items/{leader}").text
        assert "grouping_window_seconds,90" in client.get("/console/settings?export=csv").text
        assert "grouping_window_seconds" in client.get("/console/settings").text
        assert client.get("/console/items?start=2026-03-01&end=2026-02-01").status_code == 422
        assert client.get("/console/items?cursor=garbage").status_code == 422
        assert client.get("/console/audit?export=xlsx").content.startswith(b"PK")
        assert "[hidden]" in client.get("/console/audit?export=csv").text
        assert (
            client.get(f"/items/2026-10-12/{leader}", follow_redirects=False).headers["location"]
            == f"/review/items/{leader}"
        )
        assert client.get("/export.csv", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(("authorized", "expected"), [(False, 0), (True, 1)])
def test_live_review_calls_writer_only_for_explicit_approval(
    tmp_path: Path,
    alert: CanonicalItem,
    authorized: bool,
    expected: int,
) -> None:
    from triage.models import Action, PolicyDecision
    from triage.records import DecisionRecord

    async def verify() -> None:
        store = SQLiteState(tmp_path / "decision.sqlite3")
        await store.initialize()
        await store.insert(
            DecisionRecord(
                item=alert,
                decision=PolicyDecision(
                    policy_action=Action.CREATE, requires_review=True, reason="fixture"
                ),
                run_mode=RunMode.ASSISTED,
                rules_version="test",
                rule_matched=None,
            )
        )
        router = Mock(execute=AsyncMock())
        config = Settings(_env_file=None, run_mode=RunMode.ASSISTED)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(config, store, router)),
            base_url="http://testserver",
        ) as client:
            path = f"/review/items/{alert.item_id}"
            response = await client.get(path)
            assert "Authorize ServiceNow write" in response.text
            same_site = {"Origin": "http://testserver"}
            assert (await client.post(path, headers=same_site, json={})).status_code == 415
            invalid = {
                "verdict": "correct",
                "reason": "sample",
                "revision": "0",
                "action": "create",
            }
            assert (await client.post(path, headers=same_site, data=invalid)).status_code == 422
            assert (
                await client.post(
                    path,
                    headers=same_site,
                    content="verdict=agree&verdict=reject",
                    extensions={},
                )
            ).status_code == 415
            raw = b"x" * 24_001
            form = same_site | {"Content-Type": "application/x-www-form-urlencoded"}
            assert (await client.post(path, headers=form, content=raw)).status_code == 413
            assert (
                await client.post(path, headers=form, content="verdict=agree&verdict=reject")
            ).status_code == 422
            reply = await client.post(
                path,
                headers=same_site,
                data={
                    "verdict": "agree",
                    "reason": "sample",
                    "revision": "0",
                    "authorize_write": str(authorized).lower(),
                },
            )
            assert reply.status_code == 303
        stored = await store.find(alert.item_id)
        assert stored and stored.review and stored.review.write_authorized == authorized
        assert router.execute.await_count == expected

    asyncio.run(verify())


def test_admin_promotion_validates_origin_form_and_candidate_without_leaking_reason(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    store = SQLiteState(tmp_path / "admin.sqlite3")
    asyncio.run(store.initialize())
    candidate = str(uuid4())
    date = alert.received_utc.date().isoformat()
    asyncio.run(
        store.save_doc(
            "review_feedback",
            {
                "id": candidate,
                "received_date": date,
                "kind": "candidate",
                "candidate_type": "rule",
                "reviewer": "operator-account",
                "reason": "internal text",
                "action": "create",
            },
        )
    )
    with TestClient(
        create_app(Settings(_env_file=None, local_console_role="admin", local_db=store.path))
    ) as client:
        target = f"/console/feedback/{date}/{candidate}"
        good = {"status": "rejected", "reason": "example"}
        origin = {"Origin": "http://testserver"}
        form = origin | {"Content-Type": "application/x-www-form-urlencoded"}
        before = client.get("/console/feedback")
        assert target in before.text and "internal text" in before.text
        assert client.post(target, data=good).status_code == 403
        assert client.post(target, headers=origin, json=good).status_code == 415
        assert client.post(target, headers=form, content=b"x" * 6001).status_code == 413
        assert client.post(target, headers=form, content=b"\xff").status_code == 422
        bad = good | {"status": "executed"}
        assert client.post(target, headers=origin, data=bad).status_code == 422
        assert client.post(target, headers=origin, data=good | {"reason": "   "}).status_code == 422
        missing = f"/console/feedback/{date}/{uuid4()}"
        assert client.post(missing, headers=origin, data=good).status_code == 404
        assert (
            client.post(target, headers=origin, data=good, follow_redirects=False).status_code
            == 303
        )
        outcome = asyncio.run(store.load_doc("review_feedback", f"promotion-{candidate}", date))
        assert outcome and outcome["status"] == "rejected"
        after = client.get("/console/feedback")
        assert target not in after.text and "rejected" in after.text
    with TestClient(
        create_app(Settings(_env_file=None, local_console_role="viewer", local_db=store.path))
    ) as client:
        csv = client.get("/console/feedback?export=csv")
        assert "rejected" in csv.text and "operator-account" not in csv.text
        assert "internal text" not in csv.text
        assert "[hidden]" in csv.text


def test_reviewer_does_not_change_coalesced_sent_or_inbound_decisions(
    alert: CanonicalItem,
    valid_result: object,
) -> None:
    from fastapi import HTTPException

    from reviewer_app.app import ReviewInput, apply_review
    from triage.models import Action, Candidate, PolicyDecision, Source, TicketState, TriageResult
    from triage.records import DecisionRecord, ModelAudit

    assert isinstance(valid_result, TriageResult)
    record = DecisionRecord(
        item=alert,
        decision=PolicyDecision(
            policy_action=Action.REVIEW, requires_review=True, reason="fixture"
        ),
        run_mode=RunMode.SHADOW,
        rules_version="test",
        rule_matched=None,
        candidates=(
            Candidate(
                ticket="INC123", state=TicketState.OPEN, score=1, subject="open", body_text=""
            ),
            Candidate(
                ticket="INC999", state=TicketState.CLOSED, score=1, subject="closed", body_text=""
            ),
        ),
        model=ModelAudit(output=valid_result),
    )
    fields = {"verdict": "correct", "reason": "correct priority", "revision": 0}
    create = ReviewInput.model_validate(
        fields
        | {
            "action": "create",
            "priority": "1",
            "urgency": "1",
            "impact": "1",
            "category": "application",
            "assignment_group": "support",
            "short_description": "Test",
            "description": "Fixture",
        }
    )
    correction = apply_review(record, create, "reviewer")
    assert correction.proposed_servicenow_payload and correction.decision.forced_priority == 1
    assert correction.review and correction.review.prior_model
    cases = (
        (record.model_copy(update={"is_group_member": True}), create, 409),
        (record.model_copy(update={"write_state": "sent"}), create, 409),
        (
            record.model_copy(
                update={"item": alert.model_copy(update={"source": Source.SERVICENOW})}
            ),
            create,
            422,
        ),
        (record, ReviewInput.model_validate(fields), 422),
        (
            record,
            ReviewInput.model_validate(
                fields | {"action": "work_note", "number": "INC999", "work_notes": "sample"}
            ),
            422,
        ),
    )
    for existing, data, status in cases:
        with pytest.raises(HTTPException) as denied:
            apply_review(existing, data, "reviewer")
        assert denied.value.status_code == status
    note = ReviewInput.model_validate(
        fields | {"action": "work_note", "number": "INC123", "work_notes": "sample"}
    )
    saved = apply_review(record, note, "reviewer")
    assert saved.proposed_servicenow_payload == {"number": "INC123", "work_notes": "sample"}
    assert saved.decision.related_ticket == "INC123"


def test_console_rejects_bad_claims_and_legacy_prefixes(
    tmp_path: Path, alert: CanonicalItem
) -> None:
    async def verify() -> None:
        tenant, group, user = uuid4(), uuid4(), uuid4()
        store = SQLiteState(tmp_path / "auth.sqlite3")
        await store.initialize()
        auth = Settings(
            _env_file=None,
            backend="azure",
            reviewer_tenant_id=tenant,
            console_viewer_group_id=group,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(auth, store)),
            base_url="https://testserver",
        ) as client:
            assert (
                await client.get("/console", headers={"x-ms-client-principal": "bad!"})
            ).status_code == 401
            wrong_tenant = group_headers(uuid4(), user, group)
            assert (await client.get("/console", headers=wrong_tenant)).status_code == 403
            authorized = group_headers(tenant, user, group)
            for path in (f"/items/{alert.received_utc.date()}/{alert.item_id}", "/export.csv"):
                assert (await client.get(path, headers=authorized)).status_code == 403
            assert (
                await client.get(f"/console/api/items/{alert.item_id}", headers=authorized)
            ).status_code == 404

    asyncio.run(verify())
