from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

from azure.storage.blob.aio import BlobServiceClient
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from integrations.intake import BlobArchive, IntakeInput, LocalArchive, RawArchive, ingest
from integrations.runtime import credential, open_inbox
from reviewer_app.auth import azure_principal
from triage.settings import Settings
from triage.telemetry import start
from triage.worker import Publisher


def create_app(
    settings: Settings | None = None,
    raw_store: RawArchive | None = None,
    publisher: Publisher | None = None,
) -> FastAPI:
    config = settings or Settings()
    archive = raw_store
    inbox = publisher

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal archive, inbox
        start("intake", config)
        async with AsyncExitStack() as stack:
            inbox = await stack.enter_async_context(open_inbox(config))
            if config.backend == "azure":
                if not (
                    config.raw_storage_endpoint
                    and config.intake_principal_id
                    and config.reviewer_tenant_id
                ):
                    raise ValueError(
                        "Azure intake requires archive, tenant, and authorized Logic App ID"
                    )
                identity = credential(config)
                await stack.enter_async_context(identity)
                blob = BlobServiceClient(str(config.raw_storage_endpoint), credential=identity)
                await stack.enter_async_context(blob)
                archive = BlobArchive(blob.get_container_client("raw"))
            else:
                archive = LocalArchive(config.local_db.parent / "raw-mock")
            yield

    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @api.post("/intake", status_code=202)
    async def submit(request: Request) -> dict[str, str]:
        if config.backend == "azure":
            tenant, principal, _ = azure_principal(request)
            if tenant != str(config.reviewer_tenant_id) or principal != str(
                config.intake_principal_id
            ):
                raise HTTPException(403, "Intake caller is not authorized")
        elif urlsplit(str(request.url)).hostname not in ("localhost", "127.0.0.1", "testserver"):
            raise HTTPException(403, "Local intake is restricted to local hosts")
        if archive is None or inbox is None:
            raise HTTPException(503, "Intake is starting")
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 400_000:
                raise HTTPException(413, "Intake exceeds the request limit")
        try:
            item = IntakeInput.model_validate_json(data)
        except ValidationError:
            raise HTTPException(422, "Intake validation failed") from None
        result = await ingest(item, archive, inbox)
        return {"item_id": str(result.item_id)}

    return api


app = create_app()
