import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from html import escape
from typing import Literal
from urllib.parse import parse_qs, urlencode
from uuid import UUID, uuid4

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob.aio import BlobServiceClient
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from opentelemetry import trace
from pydantic import ValidationError

from integrations.runtime import credential
from jobs.console_metrics import DailyMetrics, dashboard_evidence
from jobs.evaluation import Criteria
from reviewer_app.auth import Actor
from reviewer_app.presentation import (
    action_text,
    chart,
    export_response,
    json_section,
    label,
    page,
    proposal,
    table,
)
from triage.catalog import OUTCOMES, DecisionPage, Filters, fields
from triage.models import Action, RunMode, Source
from triage.records import DecisionRecord
from triage.rules import RuleEngine
from triage.settings import Settings
from triage.storage import StateConflict, StateStore

_LOG = logging.getLogger(__name__)
_TRACER = trace.get_tracer(__name__)
_COLUMNS = [
    "Item ID",
    "Received (UTC)",
    "Source",
    "Policy action",
    "Category",
    "Priority",
    "Assignment group",
    "Confidence",
    "Mode",
    "Review",
    "Outcome",
    "Ticket",
    "Subject",
]


def current_actor(request: Request) -> Actor:
    actor = getattr(request.state, "actor", None)
    if not isinstance(actor, Actor):
        raise HTTPException(403, "Authorized group membership required")
    return actor


async def audit(store: StateStore, actor: Actor, event: str, target: str) -> None:
    now = datetime.now(UTC)
    await store.save_doc(
        "audit",
        {
            "id": str(uuid4()),
            "received_date": now.date().isoformat(),
            "at": now.isoformat(),
            "actor": actor.identity,
            "role": actor.role,
            "event": event,
            "target": target,
        },
        once=True,
    )
    with _TRACER.start_as_current_span("csr.console.audit") as span:
        span.set_attribute("csr.audit.event", event)
        span.set_attribute("csr.audit.target", target)
        span.set_attribute("csr.audit.actor", actor.identity)
    _LOG.info(
        "csr_console_audit", extra={"actor": actor.identity, "audit_event": event, "target": target}
    )


def query_filters(request: Request, **overrides: object) -> Filters:
    data = {
        key: value
        for key, value in request.query_params.items()
        if key in Filters.model_fields and key not in {"reviewer", "bursts", "reconciled"} and value
    }
    try:
        return Filters.model_validate(data | overrides)
    except ValidationError:
        raise HTTPException(422, "Invalid decision filters") from None


async def result_page(
    state: StateStore, filters: Filters, request: Request, limit: int = 50
) -> DecisionPage:
    try:
        return await state.page(filters, limit, request.query_params.get("cursor"))
    except ValueError:
        raise HTTPException(422, "Invalid continuation token") from None


async def export_records(state: StateStore, filters: Filters) -> list[DecisionRecord]:
    records: list[DecisionRecord] = []
    token = None
    while True:
        result = await state.page(filters, 500, token)
        records.extend(result.items)
        if len(records) > 5000:
            raise HTTPException(413, "Too many rows for one export; narrow the filters")
        if result.continuation is None:
            return records
        token = result.continuation


async def record_for(state: StateStore, identity: UUID) -> DecisionRecord:
    record = await state.find(identity)
    if record is None:
        raise HTTPException(404, "Decision not found")
    return record


def _query(filters: Filters, **overrides: str) -> str:
    args = {k: v for k, v in filters.model_dump(mode="json", exclude_none=True).items() if v != ""}
    return escape(urlencode(args | overrides), quote=True)


def row_values(record: DecisionRecord, actor: Actor, mode: RunMode) -> list[str]:
    meta = fields(record)
    return [
        str(record.item.item_id),
        record.item.received_utc.isoformat(),
        record.item.source,
        action_text(record, mode),
        label(meta["category"], actor),
        label(meta["priority"] or None, actor),
        label(meta["group"], actor),
        str(meta["confidence"]) if record.model.output else "Unavailable",
        record.run_mode,
        str(meta["review"]),
        label(record.reconciliation, actor),
        record.actual_ticket or record.servicenow_ticket or record.decision.related_ticket or "",
        record.item.subject if actor.admin else "[hidden]",
    ]


def next_page(base: str, filters: Filters, result: DecisionPage) -> str:
    if not result.continuation:
        return ""
    key = _query(filters, cursor=result.continuation)
    return f'<p><a rel="next" href="{base}?{key}">Next page</a></p>'


def _filter_form(filters: Filters, base: str) -> str:
    fields_spec: list[tuple[str, str, str | list[str]]] = [
        ("start", "Start date", "date"),
        ("end", "End date", "date"),
        ("source", "Source", list(Source)),
        ("action", "Policy action", list(Action)),
        ("category", "Category label", "text"),
        ("priority", "Priority", ["1", "2", "3", "4"]),
        ("group", "Assignment group label", "text"),
        ("p1", "P1", ["true", "false"]),
        ("min_confidence", "Minimum confidence", "number"),
        ("max_confidence", "Maximum confidence", "number"),
        ("review", "Review status", ["pending", "completed", "not_needed"]),
        ("outcome", "Reconciliation outcome", list(OUTCOMES)),
        ("mode", "Run mode", list(RunMode)),
        ("q", "Search classification metadata", "search"),
        ("ticket", "ServiceNow ticket", "search"),
    ]
    inputs = []
    values = filters.model_dump(mode="json")
    for key, title, kind in fields_spec:
        raw = values[key]
        value = escape(str(raw).lower() if isinstance(raw, bool) else str(raw or ""), quote=True)
        if isinstance(kind, list):
            options = '<option value="">All</option>' + "".join(
                f"<option {'selected' if value == option else ''}>{escape(option)}</option>"
                for option in kind
            )
            widget = f'<select name="{key}">{options}</select>'
        else:
            step = ' min="0" max="1" step="0.01"' if kind == "number" else ""
            widget = f'<input type="{kind}" name="{key}" value="{value}"{step}>'
        inputs.append(f"<label>{title}{widget}</label>")
    return (
        f'<form class="panel row" action="{base}">{"".join(inputs)}'
        '<button type="submit">Apply filters</button>'
        f'<a href="{base}">Clear filters</a></form>'
    )


def projection(record: DecisionRecord, actor: Actor) -> dict[str, object]:
    meta = fields(record)
    model = record.model.model_dump(mode="json")
    output = record.model.output
    if output is not None and not actor.admin:
        # A regex cannot reliably redact names in arbitrary model text.
        model["output"] = {
            "category": label(output.category, actor),
            "subcategory": label(output.subcategory, actor),
            "assignment_group": label(output.assignment_group, actor),
            "priority": output.priority,
            "urgency": output.urgency,
            "impact": output.impact,
            "duplicate_of": output.duplicate_of,
            "is_actionable": output.is_actionable,
            "is_noise": output.is_noise,
            "is_p1_candidate": output.is_p1_candidate,
            "needs_human_review": output.needs_human_review,
            "confidence": output.confidence.model_dump(mode="json"),
            "rationale": "[hidden]",
        }
    return {
        "item_id": str(record.item.item_id),
        "received_utc": record.item.received_utc.isoformat(),
        "source": record.item.source,
        "run_mode": record.run_mode,
        "policy_action": record.decision.policy_action,
        "policy_reason": label(record.decision.reason, actor),
        "related_ticket": record.decision.related_ticket,
        "requires_review": record.decision.requires_review,
        "priority": meta["priority"],
        "subject": record.item.subject if actor.admin else "[hidden]",
        "body": record.item.body_text if actor.admin else "[hidden]",
        "sender": record.item.sender if actor.admin else "[hidden]",
        "oem": label(record.item.oem_name, actor),
        "job": label(record.item.affected_job, actor),
        "fingerprint": record.item.fingerprint,
        "error_signature": record.item.error_signature if actor.admin else "[hidden]",
        "rules": record.rules_matched or ([record.rule_matched] if record.rule_matched else []),
        "rules_version": record.rules_version,
        "group_id": str(record.group_id) if record.group_id else None,
        "candidates": [
            {"ticket": c.ticket, "state": c.state, "score": c.score} for c in record.candidates
        ],
        "model": model,
        "proposed_servicenow_payload": proposal(record, actor),
        "review": (
            record.review.model_dump(mode="json", exclude={"prior_model"})
            if actor.admin
            else {
                "verdict": record.review.verdict,
                "at": record.review.reviewed_at.isoformat(),
                "reason": "[hidden]",
                "reviewer": "[hidden]",
            }
        )
        if record.review
        else None,
        "reconciliation": record.reconciliation,
        "actual_ticket": record.actual_ticket,
        "actual_fields": {
            key: label(value, actor) for key, value in (record.actual_fields or {}).items()
        },
        "latency_ms": record.latency_ms,
        "stage_latency_ms": record.stage_latency_ms,
        "write_state": record.write_state,
        "mail_state": record.mail_state,
        "servicenow_ticket": record.servicenow_ticket,
    }


async def _raw_content(settings: Settings, record: DecisionRecord) -> bytes:
    name = record.item.raw_ref.removeprefix("raw/")
    if settings.backend == "local":
        root = (settings.local_db.parent / "raw-mock").resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise HTTPException(404, "Raw message not found")
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            raise HTTPException(404, "Raw message not retained") from None
    if not settings.raw_storage_endpoint:
        raise HTTPException(503, "Raw archive endpoint is not configured")
    identity = credential(settings)
    async with (
        identity,
        BlobServiceClient(str(settings.raw_storage_endpoint), credential=identity) as client,
    ):
        try:
            download = await client.get_blob_client("raw", name).download_blob(
                offset=0, length=400_001
            )
            return await download.readall()
        except ResourceNotFoundError:
            raise HTTPException(404, "Raw message not retained") from None


def _form_origin(request: Request, settings: Settings) -> None:
    origin = (
        str(settings.reviewer_url).rstrip("/")
        if settings.reviewer_url
        else f"{request.url.scheme}://{request.url.netloc}"
    )
    if request.headers.get("origin") != origin:
        raise HTTPException(403, "Same-origin approval required")


def console_router(settings: Settings, state: Callable[[], StateStore]) -> APIRouter:
    router = APIRouter(prefix="/console")

    @router.get("")
    async def dashboard(
        request: Request,
        grain: Literal["day", "week"] = "day",
        export: Literal["csv", "xlsx"] | None = None,
    ) -> Response:
        actor = current_actor(request)
        today = datetime.now(UTC).date()
        days = [
            DailyMetrics.model_validate(doc)
            async for doc in state().docs("metrics", (today - timedelta(days=30)).isoformat(), 70)
            if doc.get("id") == "operational"
        ]
        groups: dict[date, list[DailyMetrics]] = {}
        for day in days:
            period = (
                day.received_date
                if grain == "day"
                else day.received_date - timedelta(days=day.received_date.weekday())
            )
            groups.setdefault(period, []).append(day)
        totals = DailyMetrics.combine(today, days)
        count = sum(totals.sources.values())
        cost = (
            totals.tokens_in * settings.console_input_cost_per_1k
            + totals.tokens_out * settings.console_output_cost_per_1k
        ) / 1000
        timeline = [
            (str(day), DailyMetrics.combine(day, entries))
            for day, entries in sorted(groups.items())
        ]
        series = [(day, sum(rollup.sources.values())) for day, rollup in timeline]
        measures = [["Source", "Count", "p50 latency", "p95 latency"]]
        measures.extend(
            [
                [source, str(n), totals.percentile(source, 0.5), totals.percentile(source, 0.95)]
                for source, n in sorted(totals.sources.items())
            ]
        )
        criteria = Criteria.load(settings.console_success_criteria)
        evidence, gaps = await dashboard_evidence(state(), criteria, today - timedelta(days=1))
        targets = [["Metric", "Observed", "Target"]]
        for key, value in criteria.model_dump().items():
            if key == "p95_latency_ceiling_seconds":
                specs = [(f"p95_{segment}", "<", ceiling) for segment, ceiling in value.items()]
            elif key.startswith(("min_", "max_")) and key != "min_labeled_samples_per_metric":
                kind, _, name = key.partition("_")
                specs = [(name, ">=" if kind == "min" else "<=", value)]
            else:
                specs = [(key, "", value)]
            for name, operator, target in specs:
                metric = evidence.metrics.get(name) if evidence else None
                targets.append(
                    [
                        name,
                        str(metric.value)
                        if metric and metric.value is not None
                        else "Not verified",
                        f"{operator} {target}" if target is not None else "Not set",
                    ]
                )
        summary = [["Measure", "Value"], ["Total", str(count)], ["P1", str(totals.p1)]]
        summary.extend([[action, str(totals.actions.get(action, 0))] for action in Action])
        summary.extend(
            [
                [title, f"{value / count:.1%}" if count else "Unavailable"]
                for title, value in (
                    ("Noise rate", totals.noise),
                    ("Duplicate rate", totals.duplicates),
                    ("Review rate", totals.review),
                )
            ]
        )
        summary += [
            ["Input tokens", str(totals.tokens_in)],
            ["Output tokens", str(totals.tokens_out)],
            [
                "Estimated USD (configured rates)",
                f"{cost:.2f}"
                if settings.console_input_cost_per_1k or settings.console_output_cost_per_1k
                else "Rates not set",
            ],
        ]
        series_rows = [["UTC period", "Processed", *list(Source), *list(Action)]]
        series_rows.extend(
            [
                [
                    period_label,
                    str(sum(rollup.sources.values())),
                    *[str(rollup.sources.get(source, 0)) for source in Source],
                    *[str(rollup.actions.get(action, 0)) for action in Action],
                ]
                for period_label, rollup in timeline
            ]
        )
        if export:
            return export_response(summary + measures + targets + series_rows, export)
        body = (
            '<p><a href="?grain=day">Daily</a> | <a href="?grain=week">Weekly</a> | '
            f'<a href="?grain={grain}&export=csv">CSV</a> | '
            f'<a href="?grain={grain}&export=xlsx">Excel</a></p>'
        )
        body += "<p>Completed UTC days with nightly operational rollups (last 30 days).</p>"
        body += chart(series)
        for data in (series_rows, summary, measures, targets):
            body += table(data[0], [[escape(v) for v in row] for row in data[1:]])
        gate = "Not ready" if gaps else "Evidence passed; approval required"
        body += f"<h2>Go-live gate: {gate}</h2>"
        body += "<ul>" + "".join(f"<li>{escape(gap)}</li>" for gap in gaps[:20]) + "</ul>"
        return page("Operations Console", body, actor, settings.run_mode)

    @router.get("/items")
    @router.get("/reconciliation")
    @router.get("/bursts")
    async def all_items(request: Request, export: Literal["csv", "xlsx"] | None = None) -> Response:
        actor = current_actor(request)
        base = request.url.path
        bursts = base == "/console/bursts"
        recon = base == "/console/reconciliation"
        filters = query_filters(request, bursts=bursts, reconciled=recon)
        result = (
            DecisionPage(await export_records(state(), filters), None)
            if export
            else await result_page(state(), filters, request)
        )
        rows = [row_values(record, actor, settings.run_mode) for record in result.items]
        columns = list(_COLUMNS)
        if bursts:
            columns += ["Fingerprint", "Items", "First (UTC)", "Last (UTC)"]
            for row, record in zip(rows, result.items, strict=True):
                count, first, last = await state().burst(record.item.item_id)
                row.extend([record.item.fingerprint, str(count), first or "", last or ""])
        if export:
            return export_response([columns, *rows], export)
        encoded = _query(filters)
        suffix = request.query_params.get("cursor")
        cursor = "&amp;" + escape(urlencode({"cursor": suffix})) if suffix else ""
        body = _filter_form(filters, base)
        body += (
            f'<p><a href="{base}?{encoded}{cursor}&amp;export=csv">CSV</a> | '
            f'<a href="{base}?{encoded}{cursor}&amp;export=xlsx">Excel</a></p>'
        )
        if recon:
            body += (
                '<p class="banner danger"><strong>False suppressions</strong>: '
                '<a href="?outcome=false_suppression">Inspect potential false suppressions</a></p>'
            )
        keys = {1: "received", 2: "source", 3: "action", 5: "priority", 7: "confidence"}
        headings = []
        for i, name in enumerate(columns):
            if i in keys:
                direction = "asc" if filters.direction == "desc" else "desc"
                target = _query(filters, sort=keys[i], direction=direction)
                headings.append(f'<a href="{base}?{target}">{escape(name)}</a>')
            else:
                headings.append(escape(name))
        rendered = [
            [
                f'<a href="/console/items/{row[0]}">{row[0]}</a>',
                *(escape(value) for value in row[1:]),
            ]
            for row in rows
        ]
        title = "Bursts & Duplicates" if bursts else "Shadow vs Actual" if recon else "All Items"
        return page(
            title,
            body + table(headings, rendered, html_head=True) + next_page(base, filters, result),
            actor,
            settings.run_mode,
        )

    @router.get("/api/items")
    async def items_api(request: Request) -> dict[str, object]:
        actor = current_actor(request)
        result = await result_page(state(), query_filters(request), request)
        return {
            "items": [projection(r, actor) for r in result.items],
            "continuation": result.continuation,
        }

    @router.get("/api/items/{identity}")
    async def detail_api(request: Request, identity: UUID) -> dict[str, object]:
        return projection(await record_for(state(), identity), current_actor(request))

    @router.get("/items/{identity}")
    async def detail(request: Request, identity: UUID) -> HTMLResponse:
        actor = current_actor(request)
        record = await record_for(state(), identity)
        data = projection(record, actor)
        body = f'<p class="banner">{escape(action_text(record, settings.run_mode))}</p>'
        if actor.can_review:
            body += f'<p><a href="/review/items/{identity}">Review this item</a></p>'
        if actor.admin:
            body += f'<p><a href="/console/items/{identity}/raw">Download raw message</a></p>'
        if record.group_id:
            count, first, last = await state().burst(record.group_id)
            burst: dict[str, object] = {"items": count, "first": first, "last": last}
            group = await state().group(record.item.fingerprint)
            if group and group.leader == record.group_id:
                burst["window_opened"] = group.opened_at.isoformat()
                burst["window_expires"] = group.expires_at.isoformat()
            data["burst"] = burst
        payload = proposal(record, actor)
        body += "<h2>Proposed ServiceNow payload</h2>"
        body += table(["Field", "Value"], [[escape(k), escape(v)] for k, v in payload.items()])
        body += json_section("Proposed payload JSON", payload)
        if record.review and record.review.prior_action:
            body += json_section(
                "Before review",
                {
                    "action": record.review.prior_action,
                    "ticket": record.review.prior_ticket,
                    "payload": record.review.prior_payload
                    if actor.admin
                    else {key: "[hidden]" for key in (record.review.prior_payload or {})},
                },
            )
        body += json_section("Original item, classification and evidence", data)
        return page("Item detail", body, actor, settings.run_mode)

    @router.get("/items/{identity}/raw")
    async def raw(request: Request, identity: UUID) -> Response:
        if not current_actor(request).admin:
            raise HTTPException(403, "Administrator access required")
        record = await record_for(state(), identity)
        data = await _raw_content(settings, record)
        if len(data) > 400_000:
            raise HTTPException(413, "Raw envelope exceeds the download limit")
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{identity}.json"'},
        )

    @router.get("/audit")
    async def audit_view(
        request: Request, export: Literal["csv", "xlsx"] | None = None
    ) -> Response:
        actor = current_actor(request)
        rows = [
            [
                str(doc.get(key, "")) if actor.admin or key != "actor" else "[hidden]"
                for key in ("at", "actor", "role", "event", "target")
            ]
            async for doc in state().docs("audit")
        ]
        head = ["When", "Who", "Role", "Action", "Target"]
        if export:
            return export_response([head, *rows], export)
        return page(
            "Audit Trail",
            '<p><a href="?export=csv">CSV</a> | <a href="?export=xlsx">Excel</a></p>'
            + table(head, [[escape(v) for v in row] for row in rows]),
            actor,
            settings.run_mode,
        )

    @router.get("/feedback")
    async def feedback(request: Request, export: Literal["csv", "xlsx"] | None = None) -> Response:
        actor = current_actor(request)
        head = ["Date", "Item", "Type", "Requested action", "Promotion", "Reviewer", "Reason"]
        rows, forms = [], []
        async for doc in state().docs("review_feedback"):
            if doc.get("kind") != "candidate":
                continue
            day, identity = str(doc["received_date"]), str(doc["id"])
            outcome = await state().load_doc("review_feedback", f"promotion-{identity}", day)
            rows.append(
                [
                    day,
                    str(doc.get("item_id", identity)),
                    str(doc["candidate_type"]),
                    str(doc["action"]),
                    str(outcome["status"]) if outcome else "Pending",
                    str(doc["reviewer"]) if actor.admin else "[hidden]",
                    str(doc.get("reason", "")) if actor.admin else "[hidden]",
                ]
            )
            if actor.admin and not outcome:
                route = f"/console/feedback/{escape(day)}/{escape(identity)}"
                forms.append(
                    f'<form method="post" class="panel" action="{route}">'
                    f"<p>Candidate for {escape(identity)}</p>"
                    '<label>Reason <textarea name="reason" required>'
                    '</textarea></label><button name="status" value="approved">Approve</button> '
                    '<button name="status" value="rejected">Reject</button></form>'
                )
        if export:
            return export_response([head, *rows], export)
        body = (
            "<p>Decisions are recorded only. Nothing here changes a rule or model.</p>"
            '<p><a href="?export=csv">CSV</a> | <a href="?export=xlsx">Excel</a></p>'
        )
        rendered = []
        for row in rows:
            view_row = [escape(v) for v in row]
            view_row[1] = f'<a href="/console/items/{escape(row[1], quote=True)}">{view_row[1]}</a>'
            rendered.append(view_row)
        return page(
            "Feedback & Promotions",
            body + table(head, rendered) + "".join(forms),
            actor,
            settings.run_mode,
        )

    @router.post("/feedback/{day}/{identity}")
    async def promote(request: Request, day: date, identity: UUID) -> RedirectResponse:
        actor = current_actor(request)
        if not actor.admin:
            raise HTTPException(403, "Administrator access required")
        _form_origin(request, settings)
        if (
            request.headers.get("content-type", "").split(";", 1)[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(415, "Expected URL-encoded approval")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 6000:
                raise HTTPException(413, "Approval exceeds the request limit")
        try:
            values = parse_qs(body.decode(), max_num_fields=2)
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Invalid promotion form") from None
        status, reason = values.get("status", []), values.get("reason", [])
        if (
            len(status) != 1
            or status[0] not in ("approved", "rejected")
            or len(reason) != 1
            or not 1 <= len(reason[0].strip()) <= 1000
        ):
            raise HTTPException(422, "Select a status and provide a reason")
        partition = day.isoformat()
        doc = await state().load_doc("review_feedback", str(identity), partition)
        if not doc or doc.get("kind") != "candidate":
            raise HTTPException(404, "Promotion candidate not found")
        try:
            await state().save_doc(
                "review_feedback",
                {
                    "id": f"promotion-{identity}",
                    "received_date": partition,
                    "kind": "promotion",
                    "status": status[0],
                    "reason": reason[0].strip(),
                    "actor": actor.identity,
                    "at": datetime.now(UTC).isoformat(),
                },
                once=True,
            )
        except StateConflict:
            raise HTTPException(409, "Promotion already decided") from None
        await audit(state(), actor, f"promotion_{status[0]}", str(identity))
        return RedirectResponse("/console/feedback", status_code=303)

    @router.get("/settings")
    async def settings_view(
        request: Request, export: Literal["csv", "xlsx"] | None = None
    ) -> Response:
        actor = current_actor(request)
        safe = {
            "run_mode": settings.run_mode,
            "confidence_threshold": settings.confidence_threshold,
            "create_confidence_threshold": settings.create,
            "duplicate_confidence_threshold": settings.duplicate,
            "suppress_confidence_threshold": settings.suppress,
            "grouping_window_seconds": settings.grouping_window_seconds,
            "rules_version": RuleEngine.load(settings.rules_path).version,
            "triage_model_deployment": settings.triage_model_deployment,
            "escalation_model_deployment": settings.escalation_model_deployment,
            "llm_mode": settings.llm_mode,
            "enable_vector_dedup": settings.enable_vector_dedup,
            "enable_escalation_model": settings.enable_escalation_model,
            "console_input_cost_per_1k": settings.console_input_cost_per_1k,
            "console_output_cost_per_1k": settings.console_output_cost_per_1k,
        }
        if export:
            return export_response(
                [["Setting", "Value"], *[[key, str(value)] for key, value in safe.items()]], export
            )
        return page(
            "Settings",
            '<p><a href="?export=csv">CSV</a> | <a href="?export=xlsx">Excel</a></p>'
            + json_section("App settings", safe),
            actor,
            settings.run_mode,
        )

    return router
