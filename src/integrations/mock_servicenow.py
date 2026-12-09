import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from pydantic import TypeAdapter

from integrations.servicenow import SN_DATE


def create_app(rows: list[dict[str, str]] | None = None) -> FastAPI:
    app = FastAPI(title="Synthetic ServiceNow")
    stamp = (datetime.now(UTC) - timedelta(minutes=5)).strftime(SN_DATE)
    records = (
        rows
        if rows is not None
        else [
            {
                "sys_id": "0" * 31 + "1",
                "number": "INC1001",
                "state": "2",
                "short_description": "Synthetic load failure",
                "description": "Example nightly load failed",
                "sys_updated_on": stamp,
                "closed_at": "",
                "u_oem_name": "example-oem",
                "u_affected_job": "example-load",
            }
        ]
    )
    writes = 0

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/_mock/effects")
    async def effects() -> dict[str, int]:
        return {"write_requests": writes}

    @app.get("/api/now/table/incident")
    async def incidents(
        sysparm_query: str,
        sysparm_fields: str,
        sysparm_limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> dict[str, list[dict[str, str]]]:
        selected = records
        for clause in sysparm_query.split("^"):
            if clause.startswith("sys_updated_on>="):
                selected = [row for row in selected if row["sys_updated_on"] >= clause[16:]]
            elif clause.startswith("sys_updated_on<="):
                selected = [row for row in selected if row["sys_updated_on"] <= clause[16:]]
            elif clause.startswith("sys_id>"):
                selected = [row for row in selected if row["sys_id"] > clause[7:]]
            elif "=" in clause:
                field, _, value = clause.partition("=")
                selected = [row for row in selected if row.get(field) == value]
            elif clause != "ORDERBYsys_id":
                raise HTTPException(400, "Unsupported mock query")
        selected = sorted(selected, key=lambda row: row["sys_id"])[:sysparm_limit]
        fields = sysparm_fields.split(",")
        return {"result": [{key: row.get(key, "") for key in fields} for row in selected]}

    @app.post("/api/now/table/incident", status_code=201)
    async def create(payload: dict[str, str]) -> dict[str, dict[str, str]]:
        nonlocal writes
        writes += 1
        record = payload | {
            "number": f"INC{10000 + len(records)}",
            "sys_id": uuid4().hex,
            "state": "1",
            "sys_updated_on": datetime.now(UTC).strftime(SN_DATE),
            "closed_at": "",
        }
        records.append(record)
        return {"result": record}

    @app.patch("/api/now/table/incident/{sys_id}")
    async def note(sys_id: str, payload: dict[str, str]) -> dict[str, dict[str, str]]:
        nonlocal writes
        writes += 1
        for record in records:
            if record["sys_id"] == sys_id:
                if record["state"] not in {"1", "2", "3"}:
                    raise HTTPException(409, "Incident is closed")
                record["work_notes"] = record.get("work_notes", "") + "\n" + payload["work_notes"]
                return {"result": record}
        raise HTTPException(404, "Incident not found")

    return app


fixture = os.getenv("MOCK_SERVICENOW_FIXTURE")
app = create_app(
    TypeAdapter(list[dict[str, str]]).validate_json(Path(fixture).read_bytes()) if fixture else None
)
