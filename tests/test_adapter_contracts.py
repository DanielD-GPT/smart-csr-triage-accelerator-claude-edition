import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from azure.core.exceptions import ResourceExistsError
from pydantic import HttpUrl

from integrations import runtime, search_indexer, servicenow
from integrations.bus import ServiceBusInbox
from integrations.cosmos_state import CosmosState
from integrations.graph_mail import GraphMailer, LocalMailer
from integrations.intake import BlobArchive
from integrations.search_indexer import AzureIncidentIndex, MemoryIncidentIndex, SearchWriteError
from integrations.servicenow import Incident, ServiceNowClient, ServiceNowError
from triage.models import CanonicalItem, RunMode, TicketState
from triage.retrieval import DuplicateQuery
from triage.settings import Settings


def context() -> AsyncMock:
    value = AsyncMock()
    value.__aenter__.return_value = value
    return value


def test_azure_runtime_opens_managed_clients_and_fails_missing_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        identity, cosmos, bus = context(), context(), context()
        cosmos.get_database_client = Mock(return_value=Mock())
        managed = Mock(return_value=identity)
        default = Mock(return_value=identity)
        monkeypatch.setattr(runtime, "ManagedIdentityCredential", managed)
        monkeypatch.setattr(runtime, "DefaultAzureCredential", default)
        monkeypatch.setattr(runtime, "CosmosClient", Mock(return_value=cosmos))
        monkeypatch.setattr(runtime, "ServiceBusClient", Mock(return_value=bus))
        config = Settings(_env_file=None, backend="azure")
        with pytest.raises(ValueError, match="COSMOS_ENDPOINT"):
            async with runtime.open_state(config):
                pytest.fail("Unexpected data connection")
        with pytest.raises(ValueError, match="SERVICEBUS_NAMESPACE"):
            async with runtime.open_inbox(config):
                pytest.fail("Unexpected message connection")
        config = config.model_copy(
            update={
                "cosmos_endpoint": HttpUrl("https://cosmos.example.invalid"),
                "servicebus_namespace": "queue.example.invalid",
                "azure_client_id": "expected-client",
            }
        )
        async with runtime.open_state(config) as state:
            assert isinstance(state, CosmosState)
        assert cosmos.get_database_client.call_args.args == ("smart-csr",)
        async with runtime.open_inbox(config) as inbox:
            assert isinstance(inbox, ServiceBusInbox) and inbox.queue == "triage-items"
        assert managed.call_count == 2 and identity.__aexit__.await_count == 2
        assert runtime.credential(Settings(_env_file=None)) is identity
        default.assert_called_once()

    asyncio.run(verify())


def test_live_servicenow_configuration_and_vault_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        base = Settings(_env_file=None)
        for config, reason in (
            (base, "must be configured"),
            (
                base.model_copy(update={"servicenow_url": HttpUrl("https://localhost/item")}),
                "origin",
            ),
            (
                base.model_copy(update={"servicenow_url": HttpUrl("https://example.invalid")}),
                "restricted",
            ),
            (
                base.model_copy(
                    update={
                        "servicenow_url": HttpUrl("https://example.invalid"),
                        "servicenow_mode": "live",
                    }
                ),
                "requires HTTPS",
            ),
        ):
            with pytest.raises(ValueError, match=reason):
                async with servicenow.open_servicenow(config):
                    pytest.fail("Unsafe adapter activation")
        vault, identity = context(), context()
        vault.get_secret.return_value = Mock(value="")
        monkeypatch.setattr(servicenow, "SecretClient", Mock(return_value=vault))
        monkeypatch.setattr(servicenow, "ManagedIdentityCredential", Mock(return_value=identity))
        monkeypatch.setattr(servicenow, "DefaultAzureCredential", Mock(return_value=identity))
        configured = base.model_copy(
            update={
                "servicenow_url": HttpUrl("https://servicenow.example.invalid"),
                "servicenow_mode": "live",
                "servicenow_client_id": "fixture",
                "key_vault_url": HttpUrl("https://vault.example.invalid"),
                "azure_client_id": "assigned",
            }
        )
        with pytest.raises(ValueError, match="secret is empty"):
            async with servicenow.open_servicenow(configured):
                pytest.fail("Empty secret accepted")
        vault.get_secret.return_value = Mock(value="synthetic credential")
        async with servicenow.open_servicenow(
            configured.model_copy(update={"azure_client_id": None})
        ) as client:
            assert client.http.base_url.host == "servicenow.example.invalid"
        assert vault.get_secret.await_count == 2 and vault.__aexit__.await_count == 2

    asyncio.run(verify())


def test_outputs_fail_closed_and_use_only_expected_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        store = Mock()
        async with runtime.open_outputs(Settings(_env_file=None), store) as shadow:
            assert shadow.writer is None and shadow.mailer is None
        config = Settings(_env_file=None, run_mode=RunMode.ASSISTED)
        with pytest.raises(ValueError, match="cannot use"):
            async with runtime.open_outputs(
                config.model_copy(update={"servicenow_mode": "live"}), store
            ):
                pytest.fail("Local environment used live ServiceNow")

        @asynccontextmanager
        async def service(_: Settings) -> AsyncIterator[Mock]:
            yield Mock()

        monkeypatch.setattr(runtime, "open_servicenow", service)
        monkeypatch.setattr(runtime, "credential", Mock(return_value=context()))
        async with runtime.open_outputs(config, store) as local:
            assert isinstance(local.mailer, LocalMailer)
        azure = config.model_copy(update={"backend": "azure", "servicenow_mode": "live"})
        with pytest.raises(ValueError, match="requires live ServiceNow"):
            async with runtime.open_outputs(azure, store):
                pytest.fail("Cloud output enabled without all settings")
        azure = azure.model_copy(
            update={
                "review_sender_address": "send@example.invalid",
                "review_inbox_address": "queue@example.invalid",
                "reviewer_url": HttpUrl("https://review.example.invalid"),
            }
        )
        async with runtime.open_outputs(azure, store) as live:
            assert isinstance(live.mailer, GraphMailer)
            assert live.mailer.recipient == "queue@example.invalid"

    asyncio.run(verify())


def test_search_vectors_are_explicit_and_partial_index_updates_surface_errors(
    monkeypatch: pytest.MonkeyPatch,
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        identity, search, project, embedding_client = context(), context(), context(), context()
        project.get_openai_client = Mock(return_value=embedding_client)
        embedding_client.embeddings.create = AsyncMock(
            return_value=Mock(data=[Mock(embedding=[0.6, 0.8])])
        )
        for name, result in (
            ("DefaultAzureCredential", identity),
            ("ManagedIdentityCredential", identity),
            ("SearchClient", search),
            ("AIProjectClient", project),
        ):
            monkeypatch.setattr(search_indexer, name, Mock(return_value=result))
        config = Settings(_env_file=None)
        with pytest.raises(ValueError, match="SEARCH_ENDPOINT"):
            async with search_indexer.open_search_index(config):
                pytest.fail("Missing endpoint accepted")
        config = config.model_copy(
            update={"search_endpoint": HttpUrl("https://search.example.invalid")}
        )
        async with search_indexer.open_search_index(config) as keyword:
            assert keyword.embeddings is None
        vector = config.model_copy(
            update={"enable_vector_dedup": True, "azure_client_id": "managed"}
        )
        with pytest.raises(ValueError, match="FOUNDRY_PROJECT_ENDPOINT"):
            async with search_indexer.open_search_index(vector):
                pytest.fail("Vector path without project")
        vector = vector.model_copy(
            update={"foundry_project_endpoint": HttpUrl("https://project.example.invalid")}
        )
        now = alert.received_utc
        incident = Incident(
            sys_id="1" * 32,
            number="INC100",
            subject="load",
            body_text="failed",
            oem="fixture",
            job="demo",
            state=TicketState.OPEN,
            updated_at=now,
            closed_at=None,
        )

        async def ranked() -> AsyncIterator[dict[str, object]]:
            yield {
                "ticket": "INC100",
                "state": "open",
                "@search.score": 1.0,
                "subject": "load",
                "body_text": "failed",
                "closed_at": None,
            }

        search.search.return_value = ranked()
        search.upload_documents.return_value = [Mock(succeeded=True)]
        async with search_indexer.open_search_index(vector) as adapter:
            assert isinstance(adapter, AzureIncidentIndex)
            assert (
                await adapter.find(
                    DuplicateQuery("fixture", "demo", "load", now - timedelta(days=1), now)
                )
            )[0].ticket == "INC100"
            assert search.search.await_args.kwargs["vector_filter_mode"] == "preFilter"
            await adapter.upsert([])
            search.upload_documents.assert_not_awaited()
            await adapter.upsert([incident])
            assert search.upload_documents.await_args.args[0][0]["content_vector"] == [0.6, 0.8]
            search.upload_documents.return_value = []
            with pytest.raises(SearchWriteError, match="partially applied"):
                await adapter.upsert([incident])
        memory = MemoryIncidentIndex()
        await memory.upsert([incident])
        assert not await memory.find(DuplicateQuery("fixture", "demo", "absent", now, now))

    asyncio.run(verify())


def test_archive_treats_existing_blob_as_success_but_does_not_ignore_other_errors() -> None:
    upload = AsyncMock(side_effect=[ResourceExistsError(), RuntimeError("unavailable")])
    archive = BlobArchive(Mock(get_blob_client=Mock(return_value=Mock(upload_blob=upload))))
    asyncio.run(archive.put("csr/item.json", b"fixture"))
    upload.assert_awaited_once_with(b"fixture", overwrite=False)
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(archive.put("csr/item.json", b"fixture"))


def test_servicenow_refuses_invalid_windows_and_unstable_pagination(alert: CanonicalItem) -> None:
    async def verify() -> None:
        row = {
            "sys_id": "1" * 32,
            "number": "INC100",
            "state": "2",
            "sys_updated_on": "2026-10-12 12:00:00",
        }
        async with httpx.AsyncClient(
            base_url="https://example.invalid",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"result": [row, row]})
            ),
        ) as http:
            client = ServiceNowClient(http, Settings(_env_file=None))
            with pytest.raises(ValueError, match="ordered"):
                await anext(client.pages(alert.received_utc, alert.received_utc))
            with pytest.raises(ServiceNowError, match="unordered or repeated"):
                await anext(
                    client.pages(alert.received_utc - timedelta(hours=1), alert.received_utc)
                )

    asyncio.run(verify())
