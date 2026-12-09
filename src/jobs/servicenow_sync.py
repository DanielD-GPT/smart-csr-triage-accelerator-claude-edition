import asyncio
import json
from datetime import UTC, datetime, timedelta

from integrations.search_indexer import IncidentIndex, open_search_index
from integrations.servicenow import IncidentFeed, open_servicenow
from triage.settings import Settings
from triage.telemetry import start


async def sync(source: IncidentFeed, index: IncidentIndex, *, end: datetime, hours: int) -> int:
    count = 0
    async for page in source.pages(end - timedelta(hours=hours), end):
        await index.upsert(page)
        count += len(page)
    return count


async def main() -> None:
    settings = Settings()
    start("sync", settings)
    if settings.servicenow_sync_hours < settings.duplicate_window_hours:
        raise ValueError("SERVICENOW_SYNC_HOURS must cover DUPLICATE_WINDOW_HOURS")
    async with open_servicenow(settings) as source, open_search_index(settings) as index:
        count = await sync(
            source, index, end=datetime.now(UTC), hours=settings.servicenow_sync_hours
        )
    print(json.dumps({"event": "servicenow_sync_completed", "incidents": count}))


if __name__ == "__main__":
    asyncio.run(main())
