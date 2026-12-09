import argparse
import asyncio
import json

from azure.identity.aio import DefaultAzureCredential
from azure.search.documents.indexes.aio import SearchIndexClient

from integrations.search_indexer import index_definition
from triage.settings import Settings


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Preview or create/update the incident search index."
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    index = index_definition(settings.search_index, vectors=settings.enable_vector_dedup)
    if not args.apply:
        print(json.dumps(index.as_dict(), indent=2))
        return
    if settings.search_endpoint is None:
        parser.error("Configure SEARCH_ENDPOINT before --apply.")
    async with (
        DefaultAzureCredential() as credential,
        SearchIndexClient(endpoint=str(settings.search_endpoint), credential=credential) as client,
    ):
        result = await client.create_or_update_index(index, allow_index_downtime=False)
    print(result.name)


if __name__ == "__main__":
    asyncio.run(main())
