import asyncio
from datetime import UTC, datetime, timedelta

from integrations.runtime import open_outputs, open_state
from triage.models import RunMode
from triage.router import EffectRouter
from triage.settings import Settings
from triage.storage import StateStore
from triage.telemetry import start


async def flush(store: StateStore, router: EffectRouter, now: datetime) -> None:
    for offset in range(2):
        day = (now - timedelta(days=offset)).date().isoformat()
        async for record in store.records(day):
            if (
                record.group_id is not None
                and not record.is_group_member
                and record.group_expires_at is not None
                and record.group_expires_at + timedelta(minutes=2) <= now
                and record.servicenow_ticket is not None
                and record.flush_state == "pending"
            ):
                members = [r async for r in store.records(group_id=record.group_id)]
                await router.flush(record, members, now)


async def main() -> None:
    settings = Settings()
    start("flush", settings)
    if settings.run_mode is RunMode.SHADOW:
        return
    async with open_state(settings) as store, open_outputs(settings, store) as router:
        await flush(store, router, datetime.now(UTC))


if __name__ == "__main__":
    asyncio.run(main())
