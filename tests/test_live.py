import asyncio
import os
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from azure.identity.aio import DefaultAzureCredential
from azure.search.documents.aio import SearchClient

from integrations.servicenow import open_servicenow
from triage.claude import check_claude_deployments
from triage.foundry import open_foundry_classifier
from triage.llm import classify_item
from triage.models import CanonicalItem
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def live_settings(*required: str) -> Settings:
    if os.getenv("RUN_LIVE_TESTS") != "1" or not all(os.getenv(name) for name in required):
        pytest.skip(f"Requires RUN_LIVE_TESTS=1 and {', '.join(required)}")
    return Settings(_env_file=None)


@pytest.mark.live
def test_foundry_live() -> None:
    if os.getenv("LLM_MODE", "").lower() == "claude":
        settings = live_settings("CLAUDE_BASE_URL", "TRIAGE_MODEL_DEPLOYMENT")
        if settings.enable_escalation_model:
            live_settings("ESCALATION_MODEL_DEPLOYMENT")
    else:
        settings = live_settings("FOUNDRY_PROJECT_ENDPOINT", "KEY_VAULT_URL")
    item = CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )

    async def run() -> None:
        if settings.llm_mode == "claude":
            await check_claude_deployments(settings, item)
            return
        async with open_foundry_classifier(settings) as classifier:
            outcome = await classify_item(item, (), classifier, settings)
        assert outcome.result is not None, outcome.failure

    asyncio.run(run())


@pytest.mark.live
def test_search_live() -> None:
    settings = live_settings("SEARCH_ENDPOINT", "SEARCH_INDEX")

    async def run() -> None:
        async with (
            DefaultAzureCredential() as credential,
            SearchClient(
                endpoint=str(settings.search_endpoint),
                index_name=settings.search_index,
                credential=credential,
            ) as client,
        ):
            hits = await client.search(
                "load",
                search_fields=["subject", "body_text"],
                filter="oem eq 'example-oem'",
                select=["ticket"],
                top=1,
            )
            assert len([hit async for hit in hits]) <= 1

    asyncio.run(run())


@pytest.mark.live
def test_servicenow_live() -> None:
    settings = live_settings("SERVICENOW_URL", "SERVICENOW_CLIENT_ID", "KEY_VAULT_URL")
    if settings.servicenow_mode != "live":
        pytest.skip("Set SERVICENOW_MODE=live to opt in to an OAuth Table API read")

    async def run() -> None:
        end = datetime.now(UTC)
        async with open_servicenow(settings) as client:
            async with aclosing(client.pages(end - timedelta(hours=1), end)) as pages:
                await anext(pages, None)

    asyncio.run(run())
