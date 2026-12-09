from collections.abc import AsyncIterator
from typing import Protocol
from uuid import UUID

from triage.catalog import Collection, DecisionPage, Filters
from triage.records import DecisionRecord, Group


class StateConflict(RuntimeError):
    """A competing worker committed state; retry from a new read."""


class StateStore(Protocol):
    async def find(self, identity: UUID) -> DecisionRecord | None: ...

    async def page(
        self, filters: Filters, limit: int, token: str | None = None
    ) -> DecisionPage: ...

    async def save_doc(
        self, collection: Collection, body: dict[str, object], *, once: bool = False
    ) -> None: ...

    async def load_doc(
        self, collection: Collection, identity: str, day: str
    ) -> dict[str, object] | None: ...

    def docs(
        self, collection: Collection, start: str = "", limit: int = 100
    ) -> AsyncIterator[dict[str, object]]: ...

    async def burst(self, identity: UUID) -> tuple[int, str | None, str | None]: ...

    async def save_reconciliation(self, day: str, counts: dict[str, int]) -> None: ...

    async def get(self, identity: UUID, day: str) -> DecisionRecord | None: ...

    async def insert(self, record: DecisionRecord) -> DecisionRecord: ...

    async def update(self, record: DecisionRecord) -> DecisionRecord: ...

    def records(
        self, day: str | None = None, *, group_id: UUID | None = None, limit: int | None = None
    ) -> AsyncIterator[DecisionRecord]: ...

    async def group(self, fingerprint: str) -> Group | None: ...

    async def open_group(self, group: Group, prior: Group | None) -> None: ...
