import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from azure.search.documents.aio import SearchClient

from integrations.mock_servicenow import create_app
from integrations.search_indexer import (
    AzureIncidentIndex,
    MemoryIncidentIndex,
    SearchWriteError,
    index_definition,
)
from integrations.servicenow import Incident, ServiceNowClient, ServiceNowError
from jobs.servicenow_sync import sync
from triage.models import CanonicalItem, TicketState
from triage.retrieval import DuplicateQuery, retrieve
from triage.settings import Settings


def _row(num: int, **overrides: str) -> dict[str, str]:
    return {
        "sys_id": f"{num:032x}",
        "number": f"INC{num:04}",
        "state": "2",
        "short_description": "Example nightly load failed",
        "description": "Load failure",
        "sys_updated_on": "2026-10-12 13:15:00",
        "closed_at": "",
        "u_oem_name": "EXAMPLE-OEM",
        "u_affected_job": "example-load",
    } | overrides


def test_mock_sync_filters_recency_oem_and_job_and_keeps_closed(alert: CanonicalItem) -> None:
    async def run() -> None:
        rows = [
            _row(1),
            _row(2, state="7", closed_at="2026-10-12 13:00:00"),
            _row(3, u_oem_name="other"),
            _row(4, u_affected_job="other"),
            _row(5, sys_updated_on="2026-10-09 16:00:00"),
            _row(6, state="99"),
            _row(7),
        ]
        transport = httpx.ASGITransport(app=create_app(rows))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://mock-servicenow"
        ) as http:
            feed = ServiceNowClient(http, Settings(_env_file=None, servicenow_page_size=2))
            index = MemoryIncidentIndex()
            for _ in range(2):
                assert await sync(feed, index, end=alert.received_utc, hours=96) == 7
            matches = await retrieve(index, alert, 24)
            assert [candidate.ticket for candidate in matches] == ["INC0007", "INC0006", "INC0002"]
            assert [candidate.state for candidate in matches] == [
                TicketState.OPEN,
                TicketState.UNKNOWN,
                TicketState.CLOSED,
            ]
            assert await retrieve(index, alert.model_copy(update={"affected_job": ""}), 24) == ()

    asyncio.run(run())


def test_servicenow_fails_if_paginated_scan_is_incomplete(alert: CanonicalItem) -> None:
    async def run() -> None:
        transport = httpx.ASGITransport(app=create_app([_row(1), _row(2), _row(3)]))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://mock-servicenow"
        ) as http:
            feed = ServiceNowClient(
                http, Settings(_env_file=None, servicenow_page_size=1, servicenow_max_pages=2)
            )
            with pytest.raises(ServiceNowError, match="page limit"):
                await sync(feed, MemoryIncidentIndex(), end=alert.received_utc, hours=24)

    asyncio.run(run())


def test_servicenow_retries_throttling_and_does_not_log_error_body() -> None:
    async def run() -> None:
        calls = 0

        def responder(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(401, text="sensitive synthetic error text")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(responder), base_url="https://example.invalid"
        ) as http:
            client = ServiceNowClient(http, Settings(_env_file=None))
            with pytest.raises(ServiceNowError, match=r"^ServiceNow returned HTTP 401$"):
                await client.request("GET", "/api/now/table/incident", retry=True)
        assert calls == 2

    asyncio.run(run())


def test_search_escapes_odata_and_excludes_future_tickets() -> None:
    async def results() -> AsyncIterator[dict[str, object]]:
        yield {
            "ticket": "INC1001",
            "state": "closed",
            "subject": "Load failure",
            "body_text": "",
            "closed_at": "2026-10-12T13:00:00Z",
            "@search.score": 5.0,
        }

    search = AsyncMock(return_value=results())
    client = Mock(spec=SearchClient, search=search)
    end = datetime(2026, 10, 12, 14, tzinfo=UTC)
    query = DuplicateQuery("o'neil", "example job", "load failed", end - timedelta(hours=24), end)
    matches = asyncio.run(AzureIncidentIndex(client).find(query))
    assert matches[0].closed_at == end - timedelta(hours=1)
    args = search.await_args
    assert args is not None
    assert args.args == ("load failed",)
    assert "oem eq 'o''neil'" in args.kwargs["filter"]
    assert "updated_at le 2026-10-12T14:00:00+00:00" in args.kwargs["filter"]
    assert args.kwargs["top"] == 3


def test_search_rejects_partial_upload() -> None:
    client = Mock(
        spec=SearchClient, upload_documents=AsyncMock(return_value=[Mock(succeeded=False)])
    )
    incident = Incident(
        sys_id="1" * 32,
        number="INC1001",
        state=TicketState.OPEN,
        oem="example",
        job="example",
        subject="issue",
        body_text="",
        updated_at=datetime.now(UTC),
        closed_at=None,
    )
    with pytest.raises(SearchWriteError, match="partially applied"):
        asyncio.run(AzureIncidentIndex(client).upsert([incident]))


def test_vector_index_is_opt_in() -> None:
    keyword = index_definition("demo", vectors=False)
    hybrid = index_definition("demo", vectors=True)
    assert "vectorSearch" not in keyword.as_dict()
    assert "vectorSearch" in hybrid.as_dict()
    assert any(field.get("dimensions") == 3072 for field in hybrid.as_dict()["fields"])
