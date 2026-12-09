import argparse
import asyncio
import csv
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import UUID

import httpx
from pydantic import BaseModel, TypeAdapter

from integrations.bus import SQLiteInbox
from integrations.intake import IntakeInput, intake_id
from integrations.search_indexer import MemoryIncidentIndex
from integrations.servicenow import SN_DATE, Incident
from integrations.sqlite_state import SQLiteState
from jobs.evaluation import Criteria, Observation, failures, measure
from triage.llm import FixtureClassifier
from triage.models import Action, CanonicalItem, RunMode, Source, TicketState, TriageResult
from triage.normalize import fingerprint
from triage.records import DecisionRecord
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.worker import Worker, drive

ROOT = Path(__file__).resolve().parents[1]


class Case(BaseModel):
    id: str
    subject: str
    expected: Action
    source: Source = Source.ALERT_MAILBOX
    p1: bool = False
    ticket: str | None = None
    closed: bool = False


def fixtures(
    cases: list[Case], now: datetime
) -> tuple[list[IntakeInput], dict[UUID, TriageResult], list[Incident]]:
    sample = CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )
    fixture = TypeAdapter(dict[str, TriageResult]).validate_json(
        (ROOT / "data/sample/model_responses.json").read_bytes()
    )[str(sample.item_id)]
    items, model_data, incidents = [], {sample.item_id: fixture}, []
    for case in cases:
        if case.source is Source.SERVICENOW:
            raise ValueError(f"{case.id}: ServiceNow is a comparison source, not a replay input")
        item = IntakeInput(
            source="csr" if case.source is Source.CSR else "alert_mailbox",
            source_id=f"replay/{case.id}",
            subject=case.subject,
            body=sample.body_text,
            received_at=now,
            oem=sample.oem_name,
            job=case.id,
            error=sample.error_signature,
        )
        identity = intake_id(item.source, item.source_id)
        items.append(item)
        if case.ticket:
            incidents.append(
                Incident(
                    sys_id=identity.hex,
                    number=case.ticket,
                    state=TicketState.CLOSED if case.closed else TicketState.OPEN,
                    subject="load failed",
                    body_text="nightly report load",
                    oem=sample.oem_name,
                    job=case.id,
                    updated_at=now - timedelta(minutes=5),
                    closed_at=None,
                )
            )
        model_data[identity] = fixture.model_copy(
            update={
                "duplicate_of": case.ticket,
                "work_note": "Additional synthetic occurrence" if case.ticket else None,
            }
        )
    return items, model_data, incidents


def observe(case: Case, record: DecisionRecord, seconds: float) -> Observation:
    if (
        record.run_mode != RunMode.SHADOW
        or record.mail_state != "pending"
        or record.write_state != "pending"
        or record.servicenow_ticket is not None
    ):
        raise RuntimeError(f"Replay {case.id} recorded an external effect")
    return Observation(
        expected=case.expected,
        predicted=record.decision.policy_action,
        expected_p1=case.p1,
        predicted_p1=record.decision.forced_priority == 1,
        expected_ticket=case.ticket,
        predicted_ticket=record.decision.related_ticket,
        requires_review=record.decision.requires_review,
        latency_segment="p1" if case.p1 else "csr" if case.source is Source.CSR else "alert",
        seconds=seconds,
        predicted_fields=record.proposed_servicenow_payload or {},
        expected_fields={
            "category": "application",
            "priority": "3",
            "assignment_group": "application_support",
        }
        if case.expected is Action.CREATE and not case.p1
        else {},
    )


async def replay(cases: list[Case], db: Path) -> list[Observation]:
    state = SQLiteState(db)
    await state.initialize()
    inbox, search = SQLiteInbox(state), MemoryIncidentIndex()
    inputs, models, incidents = fixtures(cases, datetime.now(UTC))
    await search.upsert(incidents)
    worker = Worker(
        Settings(_env_file=None, run_mode=RunMode.SHADOW),
        state,
        search,
        FixtureClassifier(models),
        RuleEngine.load(ROOT / "config/rules.yaml"),
    )
    sample = CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )
    rows = []
    for case, raw in zip(cases, inputs, strict=True):
        source = Source(raw.source)
        identity = intake_id(raw.source, raw.source_id)
        digest = fingerprint(
            oem_name=raw.oem, affected_job=raw.job, error_signature=raw.error, source=source
        )
        item = sample.model_copy(
            update={
                "item_id": identity,
                "source": source,
                "affected_job": raw.job,
                "subject": raw.subject,
                "received_utc": raw.received_at,
                "raw_ref": f"raw/{identity}.json",
                "fingerprint": digest,
                "session_id": digest,
            }
        )
        start = perf_counter()
        await inbox.publish(item)
        await drive(worker, inbox, once=True)
        record = await state.get(item.item_id, item.received_utc.date().isoformat())
        if record is None:
            raise RuntimeError(f"No durable decision for replay case {case.id}")
        rows.append(observe(case, record, perf_counter() - start))
    return rows


def seed_stack(cases: list[Case], directory: Path) -> None:
    _, models, incidents = fixtures(cases, datetime.now(UTC))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "models.json").write_bytes(TypeAdapter(dict[UUID, TriageResult]).dump_json(models))
    rows = [
        {
            "sys_id": i.sys_id,
            "number": i.number,
            "state": "7" if i.state is TicketState.CLOSED else "2",
            "short_description": i.subject,
            "description": i.body_text,
            "u_oem_name": i.oem,
            "u_affected_job": i.job,
            "sys_updated_on": i.updated_at.strftime(SN_DATE),
            "closed_at": i.updated_at.strftime(SN_DATE) if i.state is TicketState.CLOSED else "",
        }
        for i in incidents
    ]
    (directory / "incidents.json").write_text(json.dumps(rows), encoding="utf-8")


async def replay_stack(cases: list[Case], intake: str, reviewer: str) -> list[Observation]:
    inputs, _, _ = fixtures(cases, datetime.now(UTC))
    async with httpx.AsyncClient(timeout=5, trust_env=False) as http:

        async def submit(case: Case, item: IntakeInput) -> Observation:
            start = perf_counter()
            accepted = await http.post(f"{intake}/intake", json=item.model_dump(mode="json"))
            accepted.raise_for_status()
            identity = intake_id(item.source, item.source_id)
            if accepted.json()["item_id"] != str(identity):
                raise RuntimeError(f"Replay {case.id} received the wrong intake ID")
            async with asyncio.timeout(45):
                while True:
                    response = await http.get(f"{reviewer}/console/api/items/{identity}")
                    if response.status_code == 404:
                        await asyncio.sleep(0.25)
                        continue
                    response.raise_for_status()
                    result = response.json()
                    if (
                        result["item_id"] != str(identity)
                        or result["run_mode"] != RunMode.SHADOW
                        or result["write_state"] != "pending"
                        or result["mail_state"] != "pending"
                        or result["servicenow_ticket"] is not None
                    ):
                        raise RuntimeError(
                            f"Replay {case.id} received wrong decision or unexpected effect"
                        )
                    return Observation(
                        expected=case.expected,
                        predicted=result["policy_action"],
                        expected_p1=case.p1,
                        predicted_p1=result["priority"] == 1,
                        expected_ticket=case.ticket,
                        predicted_ticket=result["related_ticket"],
                        requires_review=result["requires_review"],
                        latency_segment="p1"
                        if case.p1
                        else "csr"
                        if case.source is Source.CSR
                        else "alert",
                        seconds=perf_counter() - start,
                        predicted_fields=result["proposed_servicenow_payload"],
                        expected_fields={
                            "category": "application",
                            "priority": "3",
                            "assignment_group": "application_support",
                        }
                        if case.expected is Action.CREATE and not case.p1
                        else {},
                    )

        return await asyncio.gather(*(submit(c, i) for c, i in zip(cases, inputs, strict=True)))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run offline synthetic regression replay.")
    parser.add_argument("--cases", type=Path, default=ROOT / "data/eval/labeled_set.sample.json")
    parser.add_argument("--criteria", type=Path, default=ROOT / "config/success_criteria.yaml")
    parser.add_argument("--out", type=Path, default=ROOT / "reports/replay")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--seed-stack", type=Path)
    mode.add_argument("--stack", nargs=2, metavar=("INTAKE_URL", "REVIEWER_URL"))
    args = parser.parse_args()
    cases = TypeAdapter(list[Case]).validate_json(args.cases.read_bytes())
    if not cases or len({case.id for case in cases}) != len(cases):
        parser.error("Replay requires unique, nonempty cases")
    if args.seed_stack:
        seed_stack(cases, args.seed_stack)
        return
    if args.stack:
        rows = asyncio.run(replay_stack(cases, *args.stack))
    else:
        with TemporaryDirectory() as temp:
            rows = asyncio.run(replay(cases, Path(temp) / "replay.sqlite3"))
    metrics = measure(rows)
    errors = failures(metrics, Criteria.load(args.criteria))
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "metrics.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["metric", "value", "count"])
        writer.writerows((key, metric.value, metric.count) for key, metric in metrics.items())
    counts = Counter((row.expected, row.predicted) for row in rows)
    matrix = [
        "| Expected / Predicted | " + " | ".join(Action) + " |",
        "|---|" + "---:|" * len(Action),
    ]
    matrix += [
        "| " + str(exp) + " | " + " | ".join(str(counts[exp, pred]) for pred in Action) + " |"
        for exp in Action
    ]
    report = [
        "# Synthetic replay",
        "",
        "Synthetic regression only; not production evidence.",
        "",
        "## Confusion matrix",
        "",
        *matrix,
        "",
        "## Metrics",
        "",
    ]
    report += [f"- {key}: {value.value} (n={value.count})" for key, value in metrics.items()]
    report += ["", "## Gate", "", *(errors or ["Passed"])]
    (args.out / "summary.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (args.out / "observations.json").write_text(
        json.dumps([row.model_dump(mode="json") for row in rows], indent=2), encoding="utf-8"
    )
    print("\n".join(errors) if errors else f"Synthetic replay passed ({len(rows)} items)")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
