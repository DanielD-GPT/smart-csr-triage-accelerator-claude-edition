import asyncio
import json
from pathlib import Path

import httpx

from integrations.bus import SQLiteInbox
from integrations.intake import LocalArchive
from integrations.sqlite_state import SQLiteState
from jobs.intake_api import create_app
from triage.models import CanonicalItem
from triage.settings import Settings


def test_synthetic_sql_change_is_archived_then_queued_once(tmp_path: Path) -> None:
    async def run() -> None:
        state = SQLiteState(tmp_path / "intake.sqlite3")
        await state.initialize()
        queue = SQLiteInbox(state)
        archive = LocalArchive(tmp_path / "raw")
        app = create_app(Settings(_env_file=None), archive, queue)
        csr = {
            "source": "csr",
            "source_id": "EQ123/0001",
            "received_at": "2026-10-12T14:00:00Z",
            "subject": "Batch failed CSR123",
            "body": "<p>Batch failed</p>",
            "is_html": True,
            "oem": "example-oem",
            "job": "batch",
            "csr_id": "EQ123",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            accepted = await client.post("/intake", json=csr)
            assert accepted.status_code == 202
            assert (await client.post("/intake", json=csr)).json() == accepted.json()
            assert (await client.post("/intake", json=csr | {"source_id": ""})).status_code == 422
        message = await queue.receive()
        assert message is not None
        item = CanonicalItem.model_validate_json(message.body)
        assert str(item.item_id) == accepted.json()["item_id"]
        assert item.body_text == "Batch failed" and item.error_signature == "batch failed"
        archived = json.loads((tmp_path / item.raw_ref).read_text(encoding="utf-8"))
        assert archived["body"] == "<p>Batch failed</p>"
        await queue.settle(status="complete")
        assert await queue.receive() is None

    asyncio.run(run())
