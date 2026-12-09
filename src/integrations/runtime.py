from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from azure.cosmos.aio import CosmosClient
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.servicebus.aio import ServiceBusClient

from integrations.bus import ServiceBusInbox, SQLiteInbox
from integrations.cosmos_state import CosmosState
from integrations.graph_mail import GraphMailer, LocalMailer
from integrations.servicenow import open_servicenow
from integrations.servicenow_write import Mapping, ServiceNowWriter
from integrations.sqlite_state import SQLiteState
from triage.models import RunMode
from triage.router import EffectRouter, ReviewMailer
from triage.settings import Settings
from triage.storage import StateStore


def credential(settings: Settings) -> ManagedIdentityCredential | DefaultAzureCredential:
    return (
        ManagedIdentityCredential(client_id=settings.azure_client_id)
        if settings.azure_client_id
        else DefaultAzureCredential()
    )


@asynccontextmanager
async def open_outputs(settings: Settings, store: StateStore) -> AsyncIterator[EffectRouter]:
    if settings.run_mode is RunMode.SHADOW:
        yield EffectRouter(store, settings.run_mode, None, None)
        return
    if settings.backend == "local" and settings.servicenow_mode != "mock":
        raise ValueError("The local backend cannot use effect-enabled live ServiceNow")
    async with AsyncExitStack() as stack:
        servicenow = await stack.enter_async_context(open_servicenow(settings))
        writer = ServiceNowWriter(servicenow, Mapping.load(settings.servicenow_mapping_path))
        mailer: ReviewMailer = LocalMailer()
        if settings.backend == "azure":
            if not (
                settings.review_sender_address
                and settings.review_inbox_address
                and settings.reviewer_url
                and settings.servicenow_mode == "live"
            ):
                raise ValueError(
                    "Non-shadow Azure mode requires live ServiceNow and all review settings"
                )
            identity = credential(settings)
            await stack.enter_async_context(identity)
            http = await stack.enter_async_context(
                httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False)
            )
            mailer = GraphMailer(
                http,
                identity,
                settings.review_sender_address,
                settings.review_inbox_address,
                str(settings.reviewer_url),
            )
        yield EffectRouter(store, settings.run_mode, writer, mailer)


@asynccontextmanager
async def open_state(settings: Settings) -> AsyncIterator[StateStore]:
    if settings.backend == "local":
        state = SQLiteState(settings.local_db)
        await state.initialize()
        yield state
        return
    if settings.cosmos_endpoint is None:
        raise ValueError("COSMOS_ENDPOINT is required for Azure mode")
    async with (
        credential(settings) as identity,
        CosmosClient(str(settings.cosmos_endpoint), credential=identity) as client,
    ):
        yield CosmosState(client.get_database_client(settings.cosmos_database))


@asynccontextmanager
async def open_inbox(settings: Settings) -> AsyncIterator[SQLiteInbox | ServiceBusInbox]:
    async with AsyncExitStack() as stack:
        if settings.backend == "local":
            state = SQLiteState(settings.local_db)
            await state.initialize()
            yield SQLiteInbox(state)
            return
        if not settings.servicebus_namespace:
            raise ValueError("SERVICEBUS_NAMESPACE is required for Azure mode")
        identity = credential(settings)
        await stack.enter_async_context(identity)
        client = await stack.enter_async_context(
            ServiceBusClient(
                fully_qualified_namespace=settings.servicebus_namespace, credential=identity
            )
        )
        inbox = ServiceBusInbox(client, settings.servicebus_queue)
        try:
            yield inbox
        finally:
            await inbox.close()
