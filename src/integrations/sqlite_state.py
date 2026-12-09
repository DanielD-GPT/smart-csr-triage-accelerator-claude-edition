import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from pathlib import Path
from uuid import UUID

from triage.catalog import Collection, DecisionPage, Filters, cursor_decode, cursor_encode, fields
from triage.records import DecisionRecord, Group
from triage.storage import StateConflict


class SQLiteState:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def initialize(self) -> None:
        def schema(db: sqlite3.Connection) -> None:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS decisions (
                    id TEXT NOT NULL, day TEXT NOT NULL, group_id TEXT, revision INTEGER NOT NULL,
                    body TEXT NOT NULL, PRIMARY KEY (id, day)
                );
                CREATE INDEX IF NOT EXISTS decisions_queue ON decisions(day, id);
                CREATE INDEX IF NOT EXISTS decisions_group ON decisions(group_id);
                CREATE TABLE IF NOT EXISTS groups (
                    fingerprint TEXT PRIMARY KEY, leader TEXT NOT NULL, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reconciliation (
                    day TEXT PRIMARY KEY, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS console_docs (
                    collection TEXT NOT NULL, day TEXT NOT NULL, id TEXT NOT NULL,
                    data TEXT NOT NULL,
                    PRIMARY KEY (collection, day, id)
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    id TEXT PRIMARY KEY, session TEXT NOT NULL, body BLOB NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                    lease REAL NOT NULL DEFAULT 0
                );
            """)

        await self.run(schema)

    async def save_reconciliation(self, day: str, counts: dict[str, int]) -> None:
        await self.save_doc(
            "reconciliation",
            {"id": day, "received_date": day, "outcomes": counts, "human_verified": False},
        )
        await self.run(
            lambda db: (
                db.execute(
                    "INSERT INTO reconciliation VALUES (?,?) "
                    "ON CONFLICT(day) DO UPDATE SET data=excluded.data",
                    (day, json.dumps(counts)),
                ).rowcount
            )
        )

    async def run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        def work() -> T:
            with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
                return operation(db)

        return await asyncio.to_thread(work)

    async def find(self, identity: UUID) -> DecisionRecord | None:
        row = await self.run(
            lambda db: db.execute(
                "SELECT body FROM decisions WHERE id=? ORDER BY day DESC LIMIT 1", (str(identity),)
            ).fetchone()
        )
        return DecisionRecord.model_validate_json(row[0]) if row else None

    async def page(self, filters: Filters, limit: int, token: str | None = None) -> DecisionPage:
        if not 1 <= limit <= 500:
            raise ValueError("Invalid page size")
        cursor = cursor_decode(filters, token)
        conditions = filters.conditions()
        newest = filters.direction == "desc"
        results: list[tuple[str, DecisionRecord]] = []
        async for record in self.records():
            projection = fields(record)
            if not all(_matches(projection[name], op, value) for name, op, value in conditions):
                continue
            key = str(projection[f"sort_{filters.sort}"])
            if cursor is None or (key < cursor if newest else key > cursor):
                results.append((key, record))
        results.sort(key=lambda result: result[0], reverse=newest)
        next_token = cursor_encode(filters, results[limit - 1][0]) if len(results) > limit else None
        return DecisionPage([record for _, record in results[:limit]], next_token)

    async def save_doc(
        self, collection: Collection, body: dict[str, object], *, once: bool = False
    ) -> None:
        sql = "INSERT INTO console_docs VALUES (?,?,?,?)"
        if not once:
            sql += " ON CONFLICT(collection,day,id) DO UPDATE SET data=excluded.data"
        try:
            await self.run(
                lambda db: (
                    db.execute(
                        sql, (collection, body["received_date"], body["id"], json.dumps(body))
                    ).rowcount
                )
            )
        except sqlite3.IntegrityError:
            raise StateConflict("This action has already been recorded") from None

    async def load_doc(
        self, collection: Collection, identity: str, day: str
    ) -> dict[str, object] | None:
        row = await self.run(
            lambda db: db.execute(
                "SELECT data FROM console_docs WHERE collection=? AND day=? AND id=?",
                (collection, day, identity),
            ).fetchone()
        )
        if row is None:
            return None
        data: dict[str, object] = json.loads(row[0])
        return data

    async def docs(
        self, collection: Collection, start: str = "", limit: int = 100
    ) -> AsyncIterator[dict[str, object]]:
        rows = await self.run(
            lambda db: db.execute(
                "SELECT data FROM console_docs WHERE collection=? AND day>=? "
                "ORDER BY day DESC, rowid DESC LIMIT ?",
                (collection, start, limit),
            ).fetchall()
        )
        for row in rows:
            doc: dict[str, object] = json.loads(row[0])
            yield doc

    async def burst(self, identity: UUID) -> tuple[int, str | None, str | None]:
        row = await self.run(
            lambda db: db.execute(
                "SELECT COUNT(*), MIN(json_extract(body,'$.item.received_utc')), "
                "MAX(json_extract(body,'$.item.received_utc')) FROM decisions WHERE group_id=?",
                (str(identity),),
            ).fetchone()
        )
        return int(row[0]), row[1], row[2]

    async def get(self, identity: UUID, day: str) -> DecisionRecord | None:
        row = await self.run(
            lambda db: db.execute(
                "SELECT body FROM decisions WHERE id=? AND day=?", (str(identity), day)
            ).fetchone()
        )
        return DecisionRecord.model_validate_json(row[0]) if row else None

    async def insert(self, record: DecisionRecord) -> DecisionRecord:
        await self.run(
            lambda db: (
                db.execute(
                    "INSERT OR IGNORE INTO decisions (id,day,group_id,revision,body) "
                    "VALUES (?,?,?,?,?)",
                    (
                        str(record.item.item_id),
                        record.received_date,
                        str(record.group_id) if record.group_id else None,
                        record.revision,
                        record.model_dump_json(),
                    ),
                ).rowcount
            )
        )
        stored = await self.get(record.item.item_id, record.received_date)
        if stored is None:
            raise StateConflict("No decision after insert")
        return stored

    async def update(self, record: DecisionRecord) -> DecisionRecord:
        changed = await self.run(
            lambda db: (
                db.execute(
                    "UPDATE decisions SET revision=?,body=? WHERE id=? AND day=? AND revision=?",
                    (
                        record.revision,
                        record.model_dump_json(),
                        str(record.item.item_id),
                        record.received_date,
                        record.revision - 1,
                    ),
                ).rowcount
            )
        )
        if changed != 1:
            raise StateConflict("Decision revision changed")
        return record

    async def records(
        self, day: str | None = None, *, group_id: UUID | None = None, limit: int | None = None
    ) -> AsyncIterator[DecisionRecord]:
        values = (
            day,
            day,
            str(group_id) if group_id else None,
            str(group_id) if group_id else None,
            limit if limit is not None else -1,
        )
        rows = await self.run(
            lambda db: db.execute(
                "SELECT body FROM decisions WHERE (? IS NULL OR day=?) "
                "AND (? IS NULL OR group_id=?) "
                "ORDER BY day DESC, rowid DESC LIMIT ?",
                values,
            ).fetchall()
        )
        for row in rows:
            yield DecisionRecord.model_validate_json(row[0])

    async def group(self, fingerprint: str) -> Group | None:
        row = await self.run(
            lambda db: db.execute(
                "SELECT body FROM groups WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
        )
        return Group.model_validate_json(row[0]) if row else None

    async def open_group(self, group: Group, prior: Group | None) -> None:
        if prior is None:
            changed = await self.run(
                lambda db: (
                    db.execute(
                        "INSERT OR IGNORE INTO groups VALUES (?,?,?)",
                        (group.fingerprint, str(group.leader), group.model_dump_json()),
                    ).rowcount
                )
            )
        else:
            changed = await self.run(
                lambda db: (
                    db.execute(
                        "UPDATE groups SET leader=?,body=? WHERE fingerprint=? AND leader=?",
                        (
                            str(group.leader),
                            group.model_dump_json(),
                            group.fingerprint,
                            str(prior.leader),
                        ),
                    ).rowcount
                )
            )
        if changed != 1:
            raise StateConflict("Group changed")


def _matches(old: object, op: str, value: object) -> bool:
    if op == "=":
        return old == value
    if op == "contains":
        return str(value) in str(old)
    if op == "array":
        return isinstance(old, list) and value in old
    if op == "one_of":
        return isinstance(value, tuple) and old in value
    if isinstance(old, int | float) and isinstance(value, int | float):
        return old >= value if op == ">=" else old <= value
    return str(old) >= str(value) if op == ">=" else str(old) <= str(value)
