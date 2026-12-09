import argparse
import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import UTC, datetime

from integrations.runtime import open_inbox, open_outputs, open_state
from integrations.search_indexer import MemoryIncidentIndex, open_search_index
from integrations.servicenow import open_servicenow
from jobs.servicenow_sync import sync
from triage.claude import open_claude_classifier
from triage.foundry import open_foundry_classifier
from triage.llm import Classifier, FixtureClassifier
from triage.retrieval import IncidentSearch
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.telemetry import start
from triage.worker import Worker, drive


async def run(settings: Settings, *, once: bool) -> None:
    if settings.backend == "azure" and settings.llm_mode == "fake":
        raise ValueError("Synthetic classification is only supported by the local worker")
    start("worker", settings)
    async with AsyncExitStack() as stack:
        state = await stack.enter_async_context(open_state(settings))
        inbox = await stack.enter_async_context(open_inbox(settings))
        classifier: Classifier
        if settings.llm_mode == "fake":
            classifier = FixtureClassifier.load(settings.model_fixture_path)
        elif settings.llm_mode == "claude":
            classifier = await stack.enter_async_context(open_claude_classifier(settings))
        else:
            classifier = await stack.enter_async_context(open_foundry_classifier(settings))
        search: IncidentSearch
        if settings.backend == "azure":
            search = await stack.enter_async_context(open_search_index(settings))
        else:
            index = MemoryIncidentIndex()
            if settings.servicenow_url is not None:
                async with open_servicenow(settings) as source:
                    await sync(
                        source, index, end=datetime.now(UTC), hours=settings.servicenow_sync_hours
                    )
            search = index
        outputs = await stack.enter_async_context(open_outputs(settings, state))
        worker = Worker(
            settings, state, search, classifier, RuleEngine.load(settings.rules_path), outputs
        )
        await drive(worker, inbox, once=once)


def main() -> None:
    parser = argparse.ArgumentParser(description="Process the CSR triage session queue.")
    parser.add_argument("--once", action="store_true", help="Drain available deliveries and exit.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(Settings(), once=args.once))


if __name__ == "__main__":
    main()
