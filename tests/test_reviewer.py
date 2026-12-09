import asyncio
import base64
import json
from pathlib import Path
from uuid import uuid4

import httpx

from integrations.sqlite_state import SQLiteState
from reviewer_app.app import create_app
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode
from triage.records import DecisionRecord
from triage.settings import Settings


def test_reviewer_escapes_payload_protects_posts_and_audits_correction(
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        item = alert.model_copy(update={"subject": "=example <script>test</script>"})
        record = await state.insert(
            DecisionRecord(
                item=item,
                decision=PolicyDecision(
                    policy_action=Action.REVIEW, requires_review=True, reason="uncertain"
                ),
                run_mode=RunMode.SHADOW,
                rule_matched=None,
                rules_version="test",
            )
        )
        path = f"/review/items/{item.item_id}"
        app = create_app(Settings(_env_file=None), state)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            detail = await client.get(path)
            assert "&lt;script&gt;" in detail.text and "<script>" not in detail.text
            assert detail.headers["Cache-Control"] == "no-store"
            csv = await client.get("/console/items?mode=shadow&export=csv")
            assert "[hidden]" in csv.text and "=example" not in csv.text
            values = {
                "verdict": "correct",
                "action": "suppress",
                "reason": "benign",
                "revision": "0",
            }
            assert (await client.post(path, data=values)).status_code == 403
            headers = {"Origin": "http://testserver"}
            assert (await client.post(path, data=values, headers=headers)).status_code == 303
            assert (await client.post(path, data=values, headers=headers)).status_code == 409
            revised = await state.get(item.item_id, record.received_date)
            assert revised is not None and revised.review is not None
            assert (
                revised.review.reason == "benign" and revised.review.prior_action is Action.REVIEW
            )
            assert revised.decision.policy_action is Action.SUPPRESS

    asyncio.run(run())


def test_azure_reviewer_requires_authenticated_group_claim(tmp_path: Path) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "test.sqlite3")
        await state.initialize()
        tenant, group, user = uuid4(), uuid4(), uuid4()
        settings = Settings(
            _env_file=None, backend="azure", reviewer_group_id=group, reviewer_tenant_id=tenant
        )
        app = create_app(settings, state)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        ) as client:
            assert (await client.get("/")).status_code == 401
            for membership in (None, group):
                claims = [{"typ": "oid", "val": str(user)}, {"typ": "tid", "val": str(tenant)}]
                if membership:
                    claims.append({"typ": "groups", "val": str(membership)})
                principal = base64.b64encode(
                    json.dumps({"auth_typ": "aad", "claims": claims}).encode()
                )
                page = await client.get("/", headers={"x-ms-client-principal": principal.decode()})
                assert page.status_code == (303 if membership else 403)

    asyncio.run(run())
