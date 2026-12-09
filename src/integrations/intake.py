import json
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from azure.core.exceptions import ResourceExistsError
from azure.storage.blob.aio import ContainerClient
from pydantic import AwareDatetime, Field

from triage.models import CanonicalItem, Contract, Source
from triage.normalize import fingerprint, html_to_text, normalize_signature
from triage.worker import Publisher


class IntakeInput(Contract):
    source: Literal["alert_mailbox", "csr"]
    source_id: Annotated[str, Field(min_length=1, max_length=1024)]
    received_at: AwareDatetime
    subject: Annotated[str, Field(max_length=8192)]
    body: Annotated[str, Field(max_length=262_144)]
    is_html: bool = False
    sender: Annotated[str, Field(max_length=320)] = ""
    oem: Annotated[str, Field(max_length=160)] = ""
    job: Annotated[str, Field(max_length=160)] = ""
    error: Annotated[str, Field(max_length=512)] = ""
    csr_id: Annotated[str, Field(max_length=160)] | None = None


class RawArchive(Protocol):
    async def put(self, path: str, data: bytes) -> None: ...


class BlobArchive:
    def __init__(self, client: ContainerClient) -> None:
        self.client = client

    async def put(self, path: str, data: bytes) -> None:
        try:
            await self.client.get_blob_client(path).upload_blob(data, overwrite=False)
        except ResourceExistsError:
            pass


class LocalArchive:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def put(self, path: str, data: bytes) -> None:
        import asyncio

        def persist() -> None:
            target = self.path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with target.open("xb") as file:
                    file.write(data)
            except FileExistsError:
                pass

        await asyncio.to_thread(persist)


def intake_id(source: str, source_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, json.dumps(["smart-csr", source, source_id]))


async def ingest(raw: IntakeInput, archive: RawArchive, publisher: Publisher) -> CanonicalItem:
    source = Source(raw.source)
    identity = intake_id(raw.source, raw.source_id)
    path = f"{source.value}/{identity}.json"
    text = (html_to_text(raw.body) if raw.is_html else raw.body)[:16_384]
    signature = normalize_signature(raw.error or raw.subject or text)
    digest = fingerprint(
        oem_name=raw.oem,
        affected_job=raw.job,
        error_signature=signature,
        source=source,
    )
    item = CanonicalItem(
        item_id=identity,
        source=source,
        received_utc=raw.received_at,
        subject=raw.subject[:512],
        body_text=text,
        sender=raw.sender,
        oem_name=raw.oem,
        affected_job=raw.job,
        error_signature=signature,
        raw_ref=f"raw/{path}",
        csr_id=raw.csr_id or None,
        attachments_meta=(),
        fingerprint=digest,
        session_id=digest,
        priority_hint=None,
        schema_version="1.0",
    )
    await archive.put(path, raw.model_dump_json().encode())
    await publisher.publish(item)
    return item
