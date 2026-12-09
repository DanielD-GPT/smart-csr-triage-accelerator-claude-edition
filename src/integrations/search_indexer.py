from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol

from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.search.documents.aio import SearchClient
from azure.search.documents.indexes.models import (
    HnswAlgorithmConfiguration,
    SearchField,
    SearchIndex,
    VectorSearch,
    VectorSearchProfile,
)
from azure.search.documents.models import VectorizedQuery
from openai import AsyncOpenAI
from pydantic import AwareDatetime, TypeAdapter

from integrations.servicenow import Incident
from triage.models import Candidate, TicketState
from triage.normalize import clean_key, word_tokens
from triage.retrieval import DuplicateQuery
from triage.settings import Settings

_VECTOR = "content_vector"
_DIMENSIONS = 3072
_TEXT_FIELDS = ["subject", "body_text"]
_DATE = TypeAdapter(AwareDatetime)


class IncidentIndex(Protocol):
    async def upsert(self, incidents: Sequence[Incident]) -> None: ...


class SearchWriteError(RuntimeError):
    """At least one indexing action was rejected; retry the entire idempotent batch."""


class Embeddings(Protocol):
    async def embed(self, text: str) -> list[float]: ...


def index_definition(name: str, *, vectors: bool) -> SearchIndex:
    fields = [
        SearchField(name="sys_id", type="Edm.String", key=True, filterable=True),
        SearchField(name="ticket", type="Edm.String", filterable=True),
        SearchField(name="state", type="Edm.String", filterable=True),
        SearchField(name="subject", type="Edm.String", searchable=True),
        SearchField(name="body_text", type="Edm.String", searchable=True),
        SearchField(name="oem", type="Edm.String", filterable=True),
        SearchField(name="job", type="Edm.String", filterable=True),
        SearchField(name="updated_at", type="Edm.DateTimeOffset", filterable=True),
        SearchField(name="closed_at", type="Edm.DateTimeOffset"),
    ]
    if not vectors:
        return SearchIndex(name=name, fields=fields)
    fields.append(
        SearchField(
            name=_VECTOR,
            type="Collection(Edm.Single)",
            searchable=True,
            hidden=True,
            vector_search_dimensions=_DIMENSIONS,
            vector_search_profile_name="triage",
        )
    )
    return SearchIndex(
        name=name,
        fields=fields,
        vector_search=VectorSearch(
            algorithms=[HnswAlgorithmConfiguration(name="triage-hnsw")],
            profiles=[
                VectorSearchProfile(name="triage", algorithm_configuration_name="triage-hnsw")
            ],
        ),
    )


class FoundryEmbeddings:
    def __init__(self, client: AsyncOpenAI, deployment: str) -> None:
        self.client = client
        self.deployment = deployment

    async def embed(self, text: str) -> list[float]:
        response = await self.client.embeddings.create(
            input=text, model=self.deployment, dimensions=_DIMENSIONS
        )
        return response.data[0].embedding


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class AzureIncidentIndex:
    def __init__(self, client: SearchClient, embeddings: Embeddings | None = None) -> None:
        self.client = client
        self.embeddings = embeddings

    async def find(self, query: DuplicateQuery) -> tuple[Candidate, ...]:
        start = query.start.isoformat()
        end = query.end.isoformat()
        kwargs: dict[str, Any] = {}
        if self.embeddings is not None:
            kwargs = {
                "vector_queries": [
                    VectorizedQuery(
                        vector=await self.embeddings.embed(query.text),
                        fields=_VECTOR,
                        k_nearest_neighbors=50,
                    )
                ],
                "vector_filter_mode": "preFilter",
            }
        hits = await self.client.search(
            query.text,
            filter=(
                f"oem eq {_literal(query.oem)} and job eq {_literal(query.job)} "
                f"and updated_at ge {start} and updated_at le {end}"
            ),
            search_fields=_TEXT_FIELDS,
            select=["ticket", "state", *_TEXT_FIELDS, "closed_at"],
            query_type="simple",
            top=3,
            **kwargs,
        )
        return tuple(
            [
                Candidate(
                    ticket=hit["ticket"],
                    state=TicketState(hit["state"]),
                    score=hit["@search.score"],
                    subject=hit["subject"],
                    body_text=hit["body_text"],
                    closed_at=_DATE.validate_python(hit["closed_at"])
                    if hit.get("closed_at")
                    else None,
                )
                async for hit in hits
            ]
        )

    async def upsert(self, incidents: Sequence[Incident]) -> None:
        records: list[dict[str, Any]] = []
        for incident in incidents:
            record: dict[str, Any] = {
                "sys_id": incident.sys_id,
                "ticket": incident.number,
                "state": incident.state.value,
                "oem": clean_key(incident.oem),
                "job": clean_key(incident.job),
                "subject": incident.subject,
                "body_text": incident.body_text,
                "updated_at": incident.updated_at.isoformat(),
                "closed_at": incident.closed_at.isoformat() if incident.closed_at else None,
            }
            if self.embeddings is not None:
                record[_VECTOR] = await self.embeddings.embed(
                    f"{incident.subject}\n{incident.body_text[:6000]}".strip() or "[empty]"
                )
            records.append(record)
        if records:
            results = await self.client.upload_documents(records)
            if len(results) != len(records) or any(not item.succeeded for item in results):
                raise SearchWriteError("AI Search incident batch was only partially applied")


class MemoryIncidentIndex:
    def __init__(self) -> None:
        self._data: dict[str, Incident] = {}

    async def upsert(self, incidents: Sequence[Incident]) -> None:
        self._data.update({incident.sys_id: incident for incident in incidents})

    async def find(self, query: DuplicateQuery) -> tuple[Candidate, ...]:
        tokens = set(word_tokens(query.text))
        ranked: list[tuple[int, Incident]] = []
        for incident in self._data.values():
            if (
                clean_key(incident.oem) == query.oem
                and clean_key(incident.job) == query.job
                and query.start <= incident.updated_at <= query.end
            ):
                score = len(
                    tokens.intersection(word_tokens(f"{incident.subject} {incident.body_text}"))
                )
                if score:
                    ranked.append((score, incident))
        ranked.sort(key=lambda hit: (hit[0], hit[1].updated_at, hit[1].sys_id), reverse=True)
        return tuple(
            Candidate(
                ticket=incident.number,
                state=incident.state,
                score=float(score),
                subject=incident.subject,
                body_text=incident.body_text,
                closed_at=incident.closed_at,
            )
            for score, incident in ranked[:3]
        )


@asynccontextmanager
async def open_search_index(settings: Settings) -> AsyncIterator[AzureIncidentIndex]:
    if settings.search_endpoint is None:
        raise ValueError("SEARCH_ENDPOINT is required for Azure AI Search")
    credential = (
        ManagedIdentityCredential(client_id=settings.azure_client_id)
        if settings.azure_client_id
        else DefaultAzureCredential()
    )
    async with (
        credential,
        SearchClient(
            endpoint=str(settings.search_endpoint),
            index_name=settings.search_index,
            credential=credential,
            retry_total=2,
        ) as search,
    ):
        if not settings.enable_vector_dedup:
            yield AzureIncidentIndex(search)
        else:
            if settings.foundry_project_endpoint is None:
                raise ValueError("Vector retrieval requires FOUNDRY_PROJECT_ENDPOINT")
            async with (
                AIProjectClient(str(settings.foundry_project_endpoint), credential) as project,
                project.get_openai_client(max_retries=1) as embeddings,
            ):
                yield AzureIncidentIndex(
                    search, FoundryEmbeddings(embeddings, settings.embedding_deployment)
                )
