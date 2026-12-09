import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Protocol
from urllib.parse import urlsplit

import httpx
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.keyvault.secrets.aio import SecretClient
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from triage.models import TicketNumber, TicketState
from triage.settings import Settings

SYS_ID = re.compile(r"[0-9a-f]{32}")
SN_DATE = "%Y-%m-%d %H:%M:%S"


class ServiceNowError(RuntimeError):
    """A ServiceNow request or wire-level contract failed."""


class Incident(BaseModel):
    model_config = ConfigDict(frozen=True)
    sys_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    number: TicketNumber
    state: TicketState
    subject: str
    body_text: str
    oem: str
    job: str
    updated_at: datetime
    closed_at: datetime | None
    created_at: datetime | None = None
    category: str = ""
    priority: str = ""
    assignment_group: str = ""


class IncidentFeed(Protocol):
    def pages(self, start: datetime, end: datetime) -> AsyncIterator[list[Incident]]: ...


class _Token(BaseModel):
    access_token: Annotated[str, StringConstraints(min_length=1)]
    expires_in: Annotated[int, Field(gt=0)] = 300


def _time(value: str) -> datetime:
    return datetime.strptime(value, SN_DATE).replace(tzinfo=UTC)


def _records(response: httpx.Response) -> list[dict[str, str]]:
    try:
        return TypeAdapter(dict[str, list[dict[str, str]]]).validate_json(response.content)[
            "result"
        ]
    except (ValidationError, KeyError) as error:
        raise ServiceNowError("ServiceNow incident list has an invalid shape") from error


class ServiceNowClient:
    def __init__(
        self, http: httpx.AsyncClient, settings: Settings, client_secret: str | None = None
    ) -> None:
        self.http = http
        self.settings = settings
        self._secret = client_secret
        self._token: str | None = None
        self._valid_until = 0.0
        self._lock = asyncio.Lock()

    async def headers(self) -> dict[str, str]:
        if self._secret is None:
            return {}
        async with self._lock:
            if self._token is not None and monotonic() < self._valid_until:
                return {"Authorization": f"Bearer {self._token}"}
            response = await self.request(
                "POST",
                "/oauth_token.do",
                retry=True,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.settings.servicenow_client_id or "",
                    "client_secret": self._secret,
                },
            )
            try:
                token = _Token.model_validate_json(response.content)
            except ValidationError:
                raise ServiceNowError("ServiceNow OAuth response has an invalid shape") from None
            self._token = token.access_token
            self._valid_until = monotonic() + max(0, token.expires_in - 30)
            return {"Authorization": f"Bearer {self._token}"}

    async def request(
        self,
        method: str,
        path: str,
        *,
        retry: bool,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        payload: dict[str, str] | None = None,
    ) -> httpx.Response:
        for attempt in range(3 if retry else 1):
            try:
                response = await self.http.request(
                    method, path, params=params, headers=headers, data=data, json=payload
                )
            except httpx.RequestError:
                if not retry or attempt == 2:
                    raise ServiceNowError("ServiceNow transport failure") from None
                await asyncio.sleep(0.25 * (2**attempt))
                continue
            if response.is_success:
                return response
            if (
                not retry
                or attempt == 2
                or not (response.status_code == 429 or response.status_code >= 500)
            ):
                raise ServiceNowError(f"ServiceNow returned HTTP {response.status_code}")
            delay = response.headers.get("Retry-After", "")
            await asyncio.sleep(
                min(int(delay), 30)
                if delay.isascii() and delay.isdigit() and len(delay) <= 6
                else 0.25 * (2**attempt)
            )
        raise AssertionError("request attempts exhausted")

    def incident(self, row: dict[str, str]) -> Incident:
        try:
            state = row["state"]
            return Incident(
                sys_id=row["sys_id"],
                number=row["number"],
                state=(
                    TicketState.OPEN
                    if state in self.settings.servicenow_open_states.split(",")
                    else TicketState.CLOSED
                    if state in self.settings.servicenow_closed_states.split(",")
                    else TicketState.UNKNOWN
                ),
                subject=row.get("short_description", "")[:512],
                body_text=row.get("description", "")[:16_384],
                oem=row.get(self.settings.servicenow_oem_field, ""),
                job=row.get(self.settings.servicenow_job_field, ""),
                updated_at=_time(row["sys_updated_on"]),
                closed_at=_time(row["closed_at"]) if row.get("closed_at") else None,
                created_at=_time(row["sys_created_on"]) if row.get("sys_created_on") else None,
                category=row.get("category", ""),
                priority=row.get("priority", ""),
                assignment_group=row.get("assignment_group", ""),
            )
        except (ValueError, KeyError):
            raise ServiceNowError("ServiceNow incident has invalid identifiers or times") from None

    async def pages(self, start: datetime, end: datetime) -> AsyncGenerator[list[Incident], None]:
        cursor = ""
        fields = (
            "sys_id,number,state,short_description,description,sys_updated_on,closed_at,"
            "sys_created_on,category,priority,assignment_group,"
            f"{self.settings.servicenow_oem_field},{self.settings.servicenow_job_field}"
        )
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("ServiceNow sync requires an ordered, timezone-aware interval")
        window = (
            f"sys_updated_on>={start.astimezone(UTC).strftime(SN_DATE)}"
            f"^sys_updated_on<={end.astimezone(UTC).strftime(SN_DATE)}"
        )
        for _ in range(self.settings.servicenow_max_pages):
            query = window + (f"^sys_id>{cursor}" if cursor else "") + "^ORDERBYsys_id"
            response = await self.request(
                "GET",
                "/api/now/table/incident",
                retry=True,
                headers=await self.headers(),
                params={
                    "sysparm_query": query,
                    "sysparm_fields": fields,
                    "sysparm_display_value": "false",
                    "sysparm_exclude_reference_link": "true",
                    "sysparm_limit": str(self.settings.servicenow_page_size),
                },
            )
            rows = _records(response)
            if not rows:
                return
            incidents = [self.incident(row) for row in rows]
            ids = [row.sys_id for row in incidents]
            if ids != sorted(set(ids)) or ids[0] <= cursor:
                raise ServiceNowError("ServiceNow returned unordered or repeated incident IDs")
            yield incidents
            cursor = ids[-1]
        raise ServiceNowError("ServiceNow page limit exceeded; sync is incomplete")


@asynccontextmanager
async def open_servicenow(settings: Settings) -> AsyncIterator[ServiceNowClient]:
    url = settings.servicenow_url
    if url is None:
        raise ValueError("SERVICENOW_URL must be configured")
    if url.path not in ("", "/") or url.username or url.password or url.query or url.fragment:
        raise ValueError("SERVICENOW_URL must be an origin with no path or credentials")
    async with httpx.AsyncClient(
        base_url=str(url), timeout=12, follow_redirects=False, trust_env=False
    ) as http:
        if settings.servicenow_mode == "mock":
            if urlsplit(str(url)).hostname not in (
                "mock-servicenow",
                "localhost",
                "127.0.0.1",
                "::1",
            ):
                raise ValueError("Mock ServiceNow is restricted to local or Compose hosts")
            yield ServiceNowClient(http, settings)
        else:
            if (
                url.scheme != "https"
                or not settings.servicenow_client_id
                or not settings.key_vault_url
            ):
                raise ValueError("Live ServiceNow requires HTTPS, client ID and Key Vault")
            credential = (
                ManagedIdentityCredential(client_id=settings.azure_client_id)
                if settings.azure_client_id
                else DefaultAzureCredential()
            )
            async with (
                credential,
                SecretClient(vault_url=str(settings.key_vault_url), credential=credential) as vault,
            ):
                secret = await vault.get_secret(settings.servicenow_client_secret_name)
                if not secret.value:
                    raise ValueError("ServiceNow client secret is empty")
                yield ServiceNowClient(http, settings, secret.value)
