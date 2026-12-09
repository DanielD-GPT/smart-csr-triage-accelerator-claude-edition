import base64
import binascii
import json
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from fastapi import HTTPException, Request

from triage.settings import Settings


class Role(StrEnum):
    VIEWER = "viewer"
    REVIEWER = "reviewer"
    ADMIN = "admin"


@dataclass(frozen=True)
class Actor:
    identity: str
    role: Role

    @property
    def can_review(self) -> bool:
        return self.role in (Role.REVIEWER, Role.ADMIN)

    @property
    def admin(self) -> bool:
        return self.role is Role.ADMIN


def actor_for(request: Request, settings: Settings) -> Actor:
    if settings.backend == "local":
        if request.url.hostname not in {"localhost", "127.0.0.1", "::1", "testserver"}:
            raise HTTPException(403, "Local review is restricted to local hosts")
        return Actor("local-reviewer", Role(settings.local_console_role))
    if settings.reviewer_tenant_id is None:
        raise HTTPException(503, "Reviewer authentication is not configured")
    tenant, reviewer, groups = azure_principal(request)
    if tenant == str(settings.reviewer_tenant_id):
        for identity, role in (
            (settings.console_admin_group_id, Role.ADMIN),
            (settings.reviewer_group_id, Role.REVIEWER),
            (settings.console_viewer_group_id, Role.VIEWER),
        ):
            if identity is not None and str(identity) in groups:
                return Actor(reviewer, role)
    raise HTTPException(403, "Authorized Entra group membership required")


def azure_principal(request: Request) -> tuple[str, str, list[str]]:
    # Container Apps Easy Auth authenticates and injects this header; direct access is prohibited.
    principal = request.headers.get("x-ms-client-principal", "")
    if not principal or len(principal) > 32768:
        raise HTTPException(401, "Entra sign-in is required")
    try:
        raw = json.loads(base64.b64decode(principal, validate=True))
        if raw["auth_typ"] != "aad":
            raise ValueError("Unexpected identity provider")
        claims = [(claim["typ"], claim["val"]) for claim in raw["claims"]]
        tenant = next(val for key, val in claims if key.rsplit("/", 1)[-1] in ("tid", "tenantid"))
        user = next(
            val for key, val in claims if key.rsplit("/", 1)[-1] in ("oid", "objectidentifier")
        )
        groups = [val for key, val in claims if key.rsplit("/", 1)[-1] == "groups"]
        reviewer = str(UUID(user))
    except (ValueError, KeyError, TypeError, StopIteration, binascii.Error):
        raise HTTPException(401, "Invalid Entra principal") from None
    return str(tenant), reviewer, groups
