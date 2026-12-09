from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from triage.models import Candidate, CanonicalItem
from triage.normalize import clean_key, normalize_signature


@dataclass(frozen=True, slots=True)
class DuplicateQuery:
    oem: str
    job: str
    text: str
    start: datetime
    end: datetime


class IncidentSearch(Protocol):
    async def find(self, query: DuplicateQuery) -> Sequence[Candidate]: ...


async def retrieve(
    search: IncidentSearch, item: CanonicalItem, window_hours: int
) -> tuple[Candidate, ...]:
    oem, job = clean_key(item.oem_name), clean_key(item.affected_job)
    text = normalize_signature(f"{item.error_signature} {item.subject} {item.body_text[:2000]}")
    if not (oem and job and text):
        return ()
    return tuple(
        (
            await search.find(
                DuplicateQuery(
                    oem,
                    job,
                    text,
                    item.received_utc - timedelta(hours=window_hours),
                    item.received_utc,
                )
            )
        )[:3]
    )
