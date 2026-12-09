import asyncio
from pathlib import Path

from integrations.runtime import open_inbox
from triage.models import CanonicalItem
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


async def main() -> None:
    settings = Settings(_env_file=None, backend="local")
    sample = CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )
    async with open_inbox(settings) as inbox:
        await inbox.publish(sample)
    print(sample.item_id)


if __name__ == "__main__":
    asyncio.run(main())
