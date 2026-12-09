import argparse
import asyncio
import json
import logging
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from integrations.runtime import open_state
from integrations.servicenow import Incident, open_servicenow
from integrations.servicenow_write import Mapping
from jobs.console_metrics import aggregate_day
from triage.models import Action, RunMode
from triage.normalize import clean_key, normalize_signature, word_tokens
from triage.records import DecisionRecord
from triage.settings import Settings
from triage.storage import StateStore
from triage.telemetry import start as start_telemetry

_LOG = logging.getLogger(__name__)


def _tokens(subject: str, body: str) -> set[str]:
    return set(word_tokens(normalize_signature(f"{subject} {body[:3000]}")))


def compare(record: DecisionRecord, history: list[Incident], mapping: Mapping) -> DecisionRecord:
    action = (
        record.review.prior_action
        if record.review and record.review.prior_action
        else record.decision.policy_action
    )
    item = record.item
    wanted_oem, wanted_job = clean_key(item.oem_name), clean_key(item.affected_job)
    if not wanted_oem or not wanted_job:
        return record.revised(reconciliation="missing_matching_metadata")
    expected = _tokens(item.subject, item.body_text)
    possible: list[tuple[float, Incident]] = []
    for incident in history:
        if clean_key(incident.oem) != wanted_oem or clean_key(incident.job) != wanted_job:
            continue
        earliest = item.received_utc - timedelta(minutes=5)
        latest = item.received_utc + timedelta(hours=24)
        if action is Action.WORK_NOTE:
            if (
                incident.number != record.decision.related_ticket
                or not earliest <= incident.updated_at <= latest
            ):
                continue
        elif incident.created_at is None or not earliest <= incident.created_at <= latest:
            continue
        observed = _tokens(incident.subject, incident.body_text)
        similarity = len(expected & observed) / max(len(expected | observed), 1)
        if similarity >= 0.60:
            possible.append((similarity, incident))
    possible.sort(key=lambda result: result[0], reverse=True)
    if len(possible) >= 2 and possible[0][0] - possible[1][0] < 0.10:
        return record.revised(reconciliation="ambiguous_match")
    if not possible:
        return record.revised(
            reconciliation="proposed_create_without_match"
            if action is Action.CREATE
            else "unverified"
        )
    actual = possible[0][1]
    fields = {
        "category": actual.category,
        "priority": actual.priority,
        "assignment_group": actual.assignment_group,
    }
    if action is Action.SUPPRESS:
        outcome = "potential_false_suppression"
        _LOG.error("triage_false_suppression", extra={"item_id": str(item.item_id)})
    elif action is Action.WORK_NOTE:
        # A Table API incident update does not establish that the desk appended a work note.
        outcome = "possible_duplicate_requires_confirmation"
    elif action is Action.CREATE and record.proposed_servicenow_payload:
        try:
            proposed = mapping.translate(record.proposed_servicenow_payload, str(item.item_id))
        except (ValueError, KeyError):
            outcome = "matched_mapping_unverified"
        else:
            proposed["priority"] = record.proposed_servicenow_payload["priority"]
            outcome = (
                "matched"
                if all(proposed.get(key) == value for key, value in fields.items())
                else "field_mismatch"
            )
    else:
        outcome = "matched_requires_review"
    return record.revised(reconciliation=outcome, actual_ticket=actual.number, actual_fields=fields)


async def reconcile(
    store: StateStore, day: date, history: list[Incident], mapping: Mapping
) -> dict[str, int]:
    counts: Counter[str] = Counter()
    async for record in store.records(day.isoformat()):
        if record.run_mode is not RunMode.SHADOW or record.is_group_member:
            continue
        result = compare(record, history, mapping)
        if (result.reconciliation, result.actual_ticket, result.actual_fields) != (
            record.reconciliation,
            record.actual_ticket,
            record.actual_fields,
        ):
            await store.update(result)
        counts[result.reconciliation or "unverified"] += 1
    summary = dict(counts)
    await store.save_reconciliation(day.isoformat(), summary)
    await aggregate_day(store, day)
    return summary


async def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile a complete past UTC day.")
    parser.add_argument(
        "--date", type=date.fromisoformat, default=datetime.now(UTC).date() - timedelta(days=2)
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    day: date = args.date
    end = datetime.combine(day + timedelta(days=2), time.min, tzinfo=UTC)
    if end > datetime.now(UTC):
        parser.error("Wait until every item has had a full 24-hour observation window.")
    start = datetime.combine(day, time.min, tzinfo=UTC) - timedelta(minutes=5)
    settings = Settings()
    start_telemetry("reconciliation", settings)
    incidents: list[Incident] = []
    async with open_servicenow(settings) as feed:
        async for page in feed.pages(start, end):
            incidents.extend(page)
    async with open_state(settings) as store:
        summary = await reconcile(
            store, day, incidents, Mapping.load(settings.servicenow_mapping_path)
        )
    report = json.dumps(
        {
            "event": "triage_reconciliation",
            "day": day.isoformat(),
            "outcomes": summary,
            "human_verified": False,
        },
        sort_keys=True,
    )
    if args.out:
        args.out.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    asyncio.run(main())
