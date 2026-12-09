from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from html import escape
from typing import Annotated, Literal
from urllib.parse import parse_qs
from uuid import UUID, uuid5

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.middleware.base import RequestResponseEndpoint

from integrations.runtime import open_outputs, open_state
from reviewer_app.auth import actor_for
from reviewer_app.operations import (
    audit,
    console_router,
    current_actor,
    export_records,
    next_page,
    projection,
    query_filters,
    record_for,
    result_page,
    row_values,
)
from reviewer_app.presentation import (
    CSS,
    action_text,
    export_response,
    json_section,
    page,
    proposal,
    scrub,
    table,
)
from triage.models import Action, PolicyDecision, RunMode, Source, TicketState, TriageResult
from triage.records import DecisionRecord, Review
from triage.router import EffectRouter
from triage.settings import Settings
from triage.storage import StateConflict, StateStore
from triage.telemetry import start

_PROPOSAL_FIELDS = (
    "short_description",
    "description",
    "category",
    "subcategory",
    "assignment_group",
    "priority",
    "urgency",
    "impact",
    "number",
    "work_notes",
)


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    verdict: Literal["agree", "correct", "reject"]
    action: Action | None = None
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    revision: Annotated[int, Field(ge=0)]
    short_description: Annotated[str, Field(max_length=160)] = ""
    description: Annotated[str, Field(max_length=4000)] = ""
    category: Annotated[str, Field(max_length=100)] = ""
    subcategory: Annotated[str, Field(max_length=100)] = ""
    assignment_group: Annotated[str, Field(max_length=100)] = ""
    priority: Literal["", "1", "2", "3", "4"] = ""
    urgency: Literal["", "1", "2", "3"] = ""
    impact: Literal["", "1", "2", "3"] = ""
    number: Annotated[str, Field(max_length=40)] = ""
    work_notes: Annotated[str, Field(max_length=2000)] = ""
    authorize_write: bool = False


def apply_review(record: DecisionRecord, data: ReviewInput, reviewer: str) -> DecisionRecord:
    if record.revision != data.revision or record.review is not None:
        raise HTTPException(409, "Decision changed or was already reviewed; reload it")
    if record.is_group_member:
        raise HTTPException(409, "Review the leader rather than a coalesced item")
    decision, proposal = record.decision, record.proposed_servicenow_payload
    original_model = record.model.output
    if data.verdict == "correct":
        if record.write_state != "pending":
            raise HTTPException(409, "Already submitted; amend the incident in ServiceNow")
        action = data.action
        if action is None or action is Action.REVIEW:
            raise HTTPException(422, "Choose create, work note, or suppress for a correction")
        if record.item.source is Source.SERVICENOW and action is not Action.SUPPRESS:
            raise HTTPException(422, "Incoming ServiceNow incidents are read-only")
        proposal = None
        related = None
        if action is Action.CREATE:
            names = _PROPOSAL_FIELDS[:8]
            proposal = {key: getattr(data, key) for key in names if getattr(data, key)}
            if not all(key in proposal for key in names if key != "subcategory"):
                raise HTTPException(422, "Complete all create fields except optional subcategory")
        elif action is Action.WORK_NOTE:
            if not data.work_notes or not any(
                candidate.ticket == data.number and candidate.state is TicketState.OPEN
                for candidate in record.candidates
            ):
                raise HTTPException(422, "Choose a supplied open candidate and enter a work note")
            proposal, related = {"number": data.number, "work_notes": data.work_notes}, data.number
        decision = PolicyDecision(
            policy_action=action,
            requires_review=False,
            reason="reviewer_corrected",
            related_ticket=related,
            forced_priority=1 if data.priority == "1" and action is Action.CREATE else None,
        )
    labels = (
        original_model.model_dump(mode="json") if isinstance(original_model, TriageResult) else None
    )
    return record.revised(
        decision=decision,
        proposed_servicenow_payload=proposal,
        review=Review(
            reviewer=reviewer,
            reviewed_at=datetime.now(UTC),
            reason=data.reason,
            approved=data.verdict != "reject",
            verdict=data.verdict,
            prior_action=record.decision.policy_action,
            prior_model=labels,
            prior_payload=record.proposed_servicenow_payload,
            prior_ticket=record.decision.related_ticket,
            write_authorized=data.authorize_write,
        ),
    )


async def _form(request: Request, settings: Settings) -> ReviewInput:
    origin = request.headers.get("origin")
    expected = (
        str(settings.reviewer_url).rstrip("/")
        if settings.reviewer_url
        else (f"{request.url.scheme}://{request.url.netloc}")
    )
    if origin != expected:
        raise HTTPException(403, "Same-origin review required")
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(415, "Expected URL-encoded review form")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 24_000:
            raise HTTPException(413, "Review exceeds the request limit")
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=16)
        if any(len(values) != 1 for values in fields.values()):
            raise ValueError("Duplicate review form fields")
        flattened = {key: values[0] for key, values in fields.items()}
        if not flattened.get("action"):
            flattened.pop("action", None)
        return ReviewInput.model_validate(flattened)
    except (ValidationError, ValueError):
        raise HTTPException(422, "Review form validation failed") from None


async def feedback_for(store: StateStore, record: DecisionRecord) -> None:
    if not record.review or record.review.verdict != "correct":
        return
    for candidate_type in ("example", "rule"):
        identity = str(uuid5(record.item.item_id, f"review-{candidate_type}"))
        await store.save_doc(
            "review_feedback",
            {
                "id": identity,
                "received_date": record.review.reviewed_at.date().isoformat(),
                "kind": "candidate",
                "candidate_type": candidate_type,
                "item_id": str(record.item.item_id),
                "action": record.decision.policy_action,
                "previous_action": record.review.prior_action,
                "reviewer": record.review.reviewer,
                "reason": record.review.reason,
            },
        )


def create_app(
    settings: Settings | None = None,
    state: StateStore | None = None,
    effects: EffectRouter | None = None,
) -> FastAPI:
    configuration = settings or Settings()
    active_store = state
    active_effects = effects

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal active_store, active_effects
        start("reviewer", configuration)
        if configuration.backend == "azure" and not (
            configuration.reviewer_group_id
            and configuration.console_admin_group_id
            and configuration.console_viewer_group_id
            and configuration.reviewer_tenant_id
            and configuration.reviewer_url
        ):
            raise ValueError("Azure console requires all three groups, tenant, and reviewer URL")
        if (
            configuration.backend == "azure"
            and len(
                {
                    configuration.reviewer_group_id,
                    configuration.console_admin_group_id,
                    configuration.console_viewer_group_id,
                }
            )
            != 3
        ):
            raise ValueError("Console and reviewer groups must be distinct")
        async with open_state(configuration) as opened:
            async with open_outputs(configuration, opened) as router:
                active_store, active_effects = opened, router
                yield

    app = FastAPI(
        title="Smart CSR review", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )

    def store() -> StateStore:
        if active_store is None:
            raise HTTPException(503, "Reviewer is starting")
        return active_store

    app.include_router(console_router(configuration, store))

    @app.middleware("http")
    async def headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.scope["path"]
        prefix = path.partition("/")[2].split("/", 1)[0]
        if prefix in ("review", "console", "items", "export.csv") or path == "/":
            try:
                actor = actor_for(request, configuration)
            except HTTPException as error:
                return Response(
                    str(error.detail),
                    status_code=error.status_code,
                    headers={"Cache-Control": "no-store"},
                )
            if prefix in ("review", "items", "export.csv") and not actor.can_review:
                return Response(
                    "Reviewer access required",
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )
            request.state.actor = actor
        response = await call_next(request)
        if prefix == "console" and request.method == "GET" and response.status_code < 400:
            route = getattr(request.scope.get("route"), "path", "/console")
            identity = request.path_params.get("identity")
            target = str(UUID(identity)) if identity else route
            await audit(store(), current_actor(request), f"view:{route}", target)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/assets/console.css")
    async def styles() -> Response:
        return Response(CSS, media_type="text/css")

    @app.get("/")
    async def index(request: Request) -> RedirectResponse:
        return RedirectResponse(
            "/review" if current_actor(request).can_review else "/console", status_code=303
        )

    @app.get("/export.csv")
    async def legacy_export() -> RedirectResponse:
        return RedirectResponse("/console/items?export=csv", status_code=303)

    @app.get("/items/{day}/{identity}")
    async def legacy_detail(day: date, identity: UUID) -> RedirectResponse:
        return RedirectResponse(f"/review/items/{identity}", status_code=303)

    @app.get("/review")
    @app.get("/review/recent")
    async def review_list(
        request: Request, export: Literal["csv", "xlsx"] | None = None
    ) -> Response:
        actor = current_actor(request)
        recent = request.url.path.endswith("/recent")
        params = (
            query_filters(request, reviewer=actor.identity, review="completed", sort="reviewed")
            if recent
            else query_filters(request, review="pending", sort="queue", direction="desc")
        )
        if export:
            records = await export_records(store(), params)
            result = None
        else:
            result = await result_page(store(), params, request)
            records = result.items
        head = ["Item", "Received", "Source", "Priority", "Action", "Outcome"]
        rows = []
        for r in records:
            values = row_values(r, actor, configuration.run_mode)
            rows.append(
                [
                    values[0],
                    values[1],
                    values[2],
                    values[5],
                    values[3],
                    f"{r.review.verdict} / {r.write_state}" if r.review else "Pending",
                ]
            )
        if export:
            return export_response([head, *rows], export)
        html_rows = [
            [
                f'<a href="/review/items/{r.item.item_id}">'
                f"{escape(scrub(r.item.subject, r.item.sender) or row[0])}</a>",
                *(escape(value) for value in row[1:]),
            ]
            for row, r in zip(rows, records, strict=True)
        ]
        query = {key: value for key, value in request.query_params.items() if key != "export"}
        from urllib.parse import urlencode

        links = " | ".join(
            f'<a href="?{escape(urlencode(query | {"export": fmt}))}">{name}</a>'
            for fmt, name in (("csv", "CSV"), ("xlsx", "Excel"))
        )
        content = f"<p>{links}</p>" + table(head, html_rows)
        if result is not None:
            content += next_page(request.url.path, params, result)
        return page(
            "My Recent Reviews" if recent else "Review Queue",
            content,
            actor,
            configuration.run_mode,
            review=True,
        )

    @app.get("/review/items/{identity}")
    async def detail(request: Request, identity: UUID) -> HTMLResponse:
        actor = current_actor(request)
        record = await record_for(store(), identity)
        members = (
            [r async for r in store().records(group_id=record.group_id, limit=25)]
            if record.group_id
            else []
        )
        evidence = "".join(
            f"<li>{r.item.received_utc.isoformat()} "
            f"{escape(scrub(r.item.subject, r.item.sender))}</li>"
            for r in members
        )
        fields = proposal(record, actor, review=True)
        inputs = "".join(
            f'<label>{name}<textarea name="{name}">'
            f"{escape(fields.get(name, ''))}</textarea></label><br>"
            for name in _PROPOSAL_FIELDS
        )
        authorize = (
            '<label><input type="checkbox" name="authorize_write" value="true">'
            "Authorize ServiceNow write</label>"
            if RunMode.SHADOW not in (record.run_mode, configuration.run_mode)
            else ""
        )
        form = (
            ""
            if record.review or record.is_group_member
            else (
                '<form method="post">'
                f'<input type="hidden" name="revision" value="{record.revision}">'
                '<label>Verdict <select name="verdict"><option>agree</option>'
                "<option>correct</option>"
                "<option>reject</option></select></label>"
                '<label>Corrected action <select name="action"><option value="">--</option>'
                "<option>create</option><option>work_note</option><option>suppress</option></select></label>"
                f'{inputs}<label>Reason <textarea name="reason" required></textarea></label>'
                f"{authorize}"
                '<button type="submit">Save review</button></form>'
            )
        )
        data = projection(record, actor)
        data["subject"] = (
            scrub(record.item.subject, record.item.sender)
            if not actor.admin
            else record.item.subject
        )
        data["body"] = (
            scrub(record.item.body_text, record.item.sender)
            if not actor.admin
            else record.item.body_text
        )
        if record.model.output and not actor.admin:
            data["review_rationale"] = scrub(record.model.output.rationale, record.item.sender)
        if record.review and (actor.admin or record.review.reviewer == actor.identity):
            data["my_review_reason"] = record.review.reason
        data["proposed_servicenow_payload"] = fields
        return page(
            "Item Review",
            f'<p class="banner">{escape(action_text(record, configuration.run_mode))}</p>'
            f"<h2>Group evidence</h2><ul>{evidence}</ul>"
            + json_section("Decision and model evidence", data)
            + form,
            actor,
            configuration.run_mode,
            review=True,
        )

    @app.post("/review/items/{identity}")
    async def submit(request: Request, identity: UUID) -> RedirectResponse:
        actor = current_actor(request)
        data = await _form(request, configuration)
        existing = await record_for(store(), identity)
        if data.authorize_write and RunMode.SHADOW in (existing.run_mode, configuration.run_mode):
            raise HTTPException(403, "Shadow decisions cannot authorize writes")
        record = apply_review(existing, data, actor.identity)
        try:
            saved = await store().update(record)
            await feedback_for(store(), saved)
            await audit(store(), actor, f"review_{data.verdict}", str(identity))
            if (
                active_effects is not None
                and data.authorize_write
                and saved.review
                and saved.review.permits_write
            ):
                await active_effects.execute(saved)
        except StateConflict:
            raise HTTPException(409, "Concurrent decision change; reload the item") from None
        return RedirectResponse(f"/review/items/{identity}", status_code=303)

    return app


app = create_app()
