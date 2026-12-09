import re
from pathlib import Path
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict

from integrations.servicenow import SYS_ID, ServiceNowClient, ServiceNowError, _records
from triage.models import TicketState
from triage.router import EffectError
from triage.settings import FieldName


class Mapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    correlation_field: FieldName
    category: dict[str, str]
    subcategory: dict[str, str]
    assignment_group: dict[str, str]
    priority_matrix: dict[str, str]
    default_p1_category: str
    default_p1_group: str
    fixed_fields: dict[FieldName, str]

    @classmethod
    def load(cls, path: Path) -> "Mapping":
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def translate(self, proposal: dict[str, str], correlation: str) -> dict[str, str]:
        result = {
            key: proposal[key] for key in ("short_description", "description", "urgency", "impact")
        }
        priority = self.priority_matrix[f"{result['urgency']}/{result['impact']}"]
        if priority != proposal["priority"]:
            raise ValueError("Proposed priority disagrees with ServiceNow urgency/impact matrix")
        result["category"] = self.category[
            proposal.get("category") or (self.default_p1_category if priority == "1" else "")
        ]
        result["assignment_group"] = self.assignment_group[
            proposal.get("assignment_group") or (self.default_p1_group if priority == "1" else "")
        ]
        if proposal.get("subcategory"):
            result["subcategory"] = self.subcategory[proposal["subcategory"]]
        if self.correlation_field in result or self.correlation_field in self.fixed_fields:
            raise ValueError("Correlation mapping overlaps another field")
        if self.fixed_fields.keys() & result.keys():
            raise ValueError("Fixed mapping cannot override decision fields")
        return self.fixed_fields | result | {self.correlation_field: correlation}


class ServiceNowWriter:
    def __init__(self, client: ServiceNowClient, mapping: Mapping) -> None:
        self.client = client
        self.mapping = mapping

    async def _lookup(self, field: str, value: str) -> list[dict[str, str]]:
        # Values are a UUID or validated internal ticket number, not an encoded query fragment.
        result = await self.client.request(
            "GET",
            "/api/now/table/incident",
            headers=await self.client.headers(),
            retry=True,
            params={
                "sysparm_query": f"{field}={value}",
                "sysparm_limit": "2",
                "sysparm_fields": "sys_id,number,state",
                "sysparm_display_value": "false",
            },
        )
        return _records(result)

    async def create(self, payload: dict[str, str], correlation: str) -> str:
        try:
            correlation = str(UUID(correlation))
            fields = self.mapping.translate(payload, correlation)
            prior = await self._lookup(self.mapping.correlation_field, correlation)
            if prior:
                if len(prior) != 1:
                    raise EffectError("ServiceNow correlation field is not unique")
                return prior[0]["number"]
            response = await self.client.request(
                "POST",
                "/api/now/table/incident",
                headers=await self.client.headers(),
                retry=False,
                payload=fields,
            )
            result: str = response.json()["result"]["number"]
            if not isinstance(result, str) or not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,39}", result):
                raise EffectError("ServiceNow did not return a valid ticket number")
            return result
        except (ServiceNowError, ValueError, KeyError, TypeError) as error:
            raise EffectError(f"ServiceNow create not confirmed ({type(error).__name__})") from None

    async def note(self, number: str, message: str) -> str:
        if not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,39}", number):
            raise EffectError("Invalid work-note ticket number")
        try:
            results = await self._lookup("number", number)
            if len(results) != 1:
                raise EffectError("Work note target is missing or ambiguous")
            row = results[0]
            state = (
                TicketState.OPEN
                if row["state"] in self.client.settings.servicenow_open_states.split(",")
                else TicketState.UNKNOWN
            )
            if state is not TicketState.OPEN or not SYS_ID.fullmatch(row["sys_id"]):
                raise EffectError("Work note target is no longer verified open")
            await self.client.request(
                "PATCH",
                f"/api/now/table/incident/{row['sys_id']}",
                headers=await self.client.headers(),
                retry=False,
                payload={"work_notes": message},
            )
            return number
        except (ServiceNowError, KeyError) as error:
            raise EffectError(
                f"ServiceNow work note not confirmed ({type(error).__name__})"
            ) from None
