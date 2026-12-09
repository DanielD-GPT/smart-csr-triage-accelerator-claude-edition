from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from azure.core import MatchConditions
from azure.cosmos.aio import ContainerProxy, DatabaseProxy
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)

from triage.catalog import Collection, DecisionPage, Filters, cursor_decode, cursor_encode, fields
from triage.records import DecisionRecord, Group
from triage.storage import StateConflict


async def _read(store: ContainerProxy, identity: str, partition: str) -> dict[str, Any] | None:
    try:
        return await store.read_item(identity, partition_key=partition)
    except CosmosResourceNotFoundError:
        return None


def _record(body: dict[str, Any]) -> DecisionRecord:
    return DecisionRecord.model_validate_json(body["payload"])


def _decision_body(record: DecisionRecord) -> dict[str, Any]:
    return {
        "id": str(record.item.item_id),
        "received_date": record.received_date,
        "group_id": str(record.group_id) if record.group_id else None,
        "revision": record.revision,
        "received_at": record.item.received_utc.isoformat(),
        "view": fields(record),
        "payload": record.model_dump_json(),
    }


class CosmosState:
    def __init__(self, database: DatabaseProxy) -> None:
        self.database = database
        self.decisions = database.get_container_client("decisions")
        self.groups = database.get_container_client("groups")
        self.reconciliation = database.get_container_client("reconciliation")

    async def save_doc(
        self, collection: Collection, body: dict[str, object], *, once: bool = False
    ) -> None:
        client = self.database.get_container_client(collection)
        if not once:
            await client.upsert_item(body)
            return
        try:
            await client.create_item(body)
        except CosmosResourceExistsError:
            raise StateConflict("This action has already been recorded") from None

    async def load_doc(
        self, collection: Collection, identity: str, day: str
    ) -> dict[str, object] | None:
        return await _read(self.database.get_container_client(collection), identity, day)

    async def docs(
        self, collection: Collection, start: str = "", limit: int = 100
    ) -> AsyncIterator[dict[str, object]]:
        if not 1 <= limit <= 10000:
            raise ValueError("Invalid document limit")
        order = "c.at" if collection == "audit" else "c.received_date"
        query = f"SELECT TOP {limit} * FROM c WHERE c.received_date >= @date ORDER BY {order} DESC"
        async for result in self.database.get_container_client(collection).query_items(
            query, parameters=[{"name": "@date", "value": start}]
        ):
            yield result

    async def find(self, identity: UUID) -> DecisionRecord | None:
        async for result in self.decisions.query_items(
            "SELECT TOP 1 c.payload FROM c WHERE c.id = @id ORDER BY c.received_date DESC",
            parameters=[{"name": "@id", "value": str(identity)}],
        ):
            return _record(result)
        return None

    async def page(self, filters: Filters, limit: int, token: str | None = None) -> DecisionPage:
        if not 1 <= limit <= 500:
            raise ValueError("Invalid page size")
        cursor = cursor_decode(filters, token)
        # Default history uses top-level fields, so documents predating the projection stay visible.
        key = "c.received_at" if filters.sort == "received" else f"c.view.sort_{filters.sort}"
        conditions, parameters = [], []
        for index, (name, op, value) in enumerate(filters.conditions()):
            field = "c.received_date" if name == "day" else f'c.view["{name}"]'
            param = f"@v{index}"
            if op == "array":
                filter_sql = f"ARRAY_CONTAINS({field}, {param})"
            elif op == "contains":
                filter_sql = f"CONTAINS({field}, {param})"
            elif op == "one_of":
                filter_sql = f"ARRAY_CONTAINS({param}, {field})"
            else:
                filter_sql = f"{field} {op} {param}"
            conditions.append(filter_sql)
            parameters.append({"name": param, "value": value})
        if filters.sort != "received":
            conditions.append(f"IS_DEFINED({key})")
        direction = filters.direction.upper()
        comparison = "<" if direction == "DESC" else ">"
        ordering = f"{key} {direction}"
        if filters.sort == "received":
            ordering += f", c.id {direction}"
        if cursor is not None:
            if filters.sort == "received":
                stamp, sep, identity = cursor.partition("|")
                if not sep or not identity:
                    raise ValueError("Invalid date continuation")
                conditions.append(
                    f"({key} {comparison} @key OR ({key} = @key AND c.id {comparison} @id))"
                )
                parameters.extend(
                    [{"name": "@key", "value": stamp}, {"name": "@id", "value": identity}]
                )
            else:
                conditions.append(f"{key} {comparison} @key")
                parameters.append({"name": "@key", "value": cursor})
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        query = (
            f"SELECT TOP {limit + 1} c.payload, c.id, {key} AS cursor "
            f"FROM c{where} ORDER BY {ordering}"
        )
        entries = [r async for r in self.decisions.query_items(query, parameters=parameters)]
        next_token = None
        if len(entries) > limit:
            last = entries[limit - 1]
            cursor_value = last["cursor"]
            if filters.sort == "received":
                cursor_value = f"{cursor_value}|{last['id']}"
            next_token = cursor_encode(filters, cursor_value)
        return DecisionPage([_record(r) for r in entries[:limit]], next_token)

    async def burst(self, identity: UUID) -> tuple[int, str | None, str | None]:
        values: list[dict[str, object]] = [{"name": "@group", "value": str(identity)}]
        query = (
            "SELECT COUNT(1) AS count, MIN(c.received_at) AS first, MAX(c.received_at) AS last "
            "FROM c WHERE c.group_id = @group"
        )
        async for r in self.decisions.query_items(query, parameters=values):
            return int(r["count"]), r.get("first"), r.get("last")
        return 0, None, None

    async def save_reconciliation(self, day: str, counts: dict[str, int]) -> None:
        await self.reconciliation.upsert_item(
            {
                "id": day,
                "received_date": day,
                "outcomes": counts,
                "human_verified": False,
            }
        )

    async def get(self, identity: UUID, day: str) -> DecisionRecord | None:
        result = await _read(self.decisions, str(identity), day)
        return _record(result) if result else None

    async def insert(self, record: DecisionRecord) -> DecisionRecord:
        try:
            return _record(await self.decisions.create_item(_decision_body(record)))
        except CosmosResourceExistsError:
            existing = await self.get(record.item.item_id, record.received_date)
            if existing is None:
                raise StateConflict("Existing decision could not be read") from None
            return existing

    async def update(self, record: DecisionRecord) -> DecisionRecord:
        body = _decision_body(record)
        old = await _read(self.decisions, body["id"], body["received_date"])
        if old is None or old["revision"] != record.revision - 1:
            raise StateConflict("Decision revision changed")
        try:
            return _record(
                await self.decisions.replace_item(
                    old,
                    body,
                    etag=old["_etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
            )
        except CosmosAccessConditionFailedError:
            raise StateConflict("Decision changed") from None

    async def records(
        self, day: str | None = None, *, group_id: UUID | None = None, limit: int | None = None
    ) -> AsyncIterator[DecisionRecord]:
        parameters: list[dict[str, Any]] = [
            {"name": "@day", "value": day},
            {"name": "@group", "value": str(group_id) if group_id else None},
        ]
        query = (
            "SELECT c.payload FROM c WHERE (IS_NULL(@day) OR c.received_date=@day) "
            "AND (IS_NULL(@group) OR c.group_id=@group) ORDER BY c.received_at DESC"
        )
        count = 0
        # VERIFY: Exercise partitioned and cross-partition reads in the deployed Cosmos account.
        async for result in self.decisions.query_items(
            query=query, parameters=parameters, partition_key=day
        ):
            if limit is not None and count >= limit:
                break
            yield _record(result)
            count += 1

    async def group(self, fingerprint: str) -> Group | None:
        body = await _read(self.groups, fingerprint, fingerprint)
        return Group.model_validate_json(body["payload"]) if body else None

    async def open_group(self, group: Group, prior: Group | None) -> None:
        body = {
            "id": group.fingerprint,
            "fingerprint": group.fingerprint,
            "leader": str(group.leader),
            "ttl": group.ttl,
            "payload": group.model_dump_json(),
        }
        try:
            if prior is None:
                await self.groups.create_item(body)
            else:
                old = await _read(self.groups, group.fingerprint, group.fingerprint)
                if old is None or old["leader"] != str(prior.leader):
                    raise StateConflict("Group changed")
                await self.groups.replace_item(
                    old,
                    body,
                    etag=old["_etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
        except (CosmosAccessConditionFailedError, CosmosResourceExistsError):
            raise StateConflict("Group changed") from None
