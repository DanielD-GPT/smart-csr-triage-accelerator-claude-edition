import argparse
import asyncio
from datetime import date
from time import time

from azure.core import MatchConditions
from azure.cosmos.aio import CosmosClient
from azure.cosmos.exceptions import CosmosAccessConditionFailedError, CosmosResourceNotFoundError

from integrations.runtime import credential
from triage.catalog import fields
from triage.records import DecisionRecord
from triage.settings import Settings


async def main() -> None:
    parser = argparse.ArgumentParser(description="Index retained decisions for console filtering.")
    parser.add_argument("day", type=date.fromisoformat, help="Process one UTC partition.")
    parser.add_argument("--apply", action="store_true", help="Patch missing projections in Cosmos.")
    parser.add_argument(
        "--retention-days",
        type=int,
        default=90,
        help="Use the deployed decision retention (if no item TTL is set).",
    )
    args = parser.parse_args()
    if not 1 <= args.retention_days <= 3650:
        parser.error("Retention must be between 1 and 3650 days")
    settings = Settings()
    if settings.cosmos_endpoint is None or settings.backend != "azure":
        parser.error("Configure BACKEND=azure and COSMOS_ENDPOINT")
    matched = updated = expired = conflicts = 0
    identity = credential(settings)
    day = args.day.isoformat()
    async with identity, CosmosClient(str(settings.cosmos_endpoint), credential=identity) as client:
        decisions = client.get_database_client(settings.cosmos_database).get_container_client(
            "decisions"
        )
        query = "SELECT c.id, c.payload, c._ts, c._etag, c.ttl FROM c WHERE NOT IS_DEFINED(c.view)"
        async for doc in decisions.query_items(query, partition_key=day):
            matched += 1
            if not args.apply:
                continue
            ttl = doc.get("ttl") or args.retention_days * 86400
            remaining = ttl if ttl == -1 else int(doc["_ts"] + ttl - time())
            if ttl != -1 and remaining <= 1:
                expired += 1
                continue
            projection = fields(DecisionRecord.model_validate_json(doc["payload"]))
            try:
                await decisions.patch_item(
                    doc["id"],
                    day,
                    [
                        {"op": "set", "path": "/view", "value": projection},
                        {"op": "set", "path": "/ttl", "value": remaining},
                    ],
                    etag=doc["_etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
            except (CosmosAccessConditionFailedError, CosmosResourceNotFoundError):
                conflicts += 1
            else:
                updated += 1
    print(f"{day}: matched={matched}, updated={updated}, expired={expired}, conflicts={conflicts}")
    if conflicts:
        raise SystemExit("Some decisions changed concurrently. Rerun the affected partition.")


if __name__ == "__main__":
    asyncio.run(main())
