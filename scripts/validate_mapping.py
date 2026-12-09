import argparse
import asyncio

from integrations.servicenow import _records, open_servicenow
from integrations.servicenow_write import Mapping
from triage.settings import Settings


async def main() -> None:
    parser = argparse.ArgumentParser(description="Validate ServiceNow mapping, read-only.")
    parser.add_argument(
        "--live", action="store_true", help="Check authorized ServiceNow option values."
    )
    args = parser.parse_args()
    settings = Settings()
    mapping = Mapping.load(settings.servicenow_mapping_path)
    p1 = {
        "priority": "1",
        "urgency": "1",
        "impact": "1",
        "short_description": "synthetic",
        "description": "synthetic",
    }
    mapping.translate(p1, "00000000-0000-0000-0000-000000000000")
    if args.live:
        if settings.servicenow_mode != "live":
            raise SystemExit("--live requires SERVICENOW_MODE=live")
        async with open_servicenow(settings) as client:
            for element, expected in (
                ("category", mapping.category),
                ("subcategory", mapping.subcategory),
            ):
                response = await client.request(
                    "GET",
                    "/api/now/table/sys_choice",
                    retry=True,
                    headers=await client.headers(),
                    params={
                        "sysparm_query": f"nameINincident,task^inactive=false^element={element}",
                        "sysparm_fields": "value",
                        "sysparm_limit": "1000",
                    },
                )
                if not set(expected.values()).issubset(
                    {row["value"] for row in _records(response)}
                ):
                    raise SystemExit(f"Unverified ServiceNow {element} choice values")
    print("Mapping check passed")


if __name__ == "__main__":
    asyncio.run(main())
