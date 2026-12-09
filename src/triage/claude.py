import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated

import httpx
from azure.core.exceptions import AzureError
from azure.identity.aio import (
    DefaultAzureCredential,
    ManagedIdentityCredential,
    get_bearer_token_provider,
)
from opentelemetry import trace
from pydantic import BaseModel, Field, ValidationError

from triage.llm import ModelCallError, ModelReply, ModelRequest, ModelStage, build_request
from triage.model_contract import triage_instructions, triage_schema
from triage.models import CanonicalItem, TriageResult
from triage.settings import Settings

_TRACER = trace.get_tracer(__name__)
type TokenCount = Annotated[int, Field(ge=0)]


class _Usage(BaseModel):
    input_tokens: TokenCount
    output_tokens: TokenCount
    cache_creation_input_tokens: TokenCount | None = None
    cache_read_input_tokens: TokenCount | None = None


class _Message(BaseModel):
    stop_reason: str | None
    content: list[dict[str, object]]
    usage: _Usage


class ClaudeClassifier:
    def __init__(
        self,
        client: httpx.AsyncClient,
        token: Callable[[], Awaitable[str]],
        primary: str,
        escalation: str | None,
    ) -> None:
        self._client = client
        self._token = token
        self._primary = primary
        self._escalation = escalation
        self._instructions = triage_instructions()
        self._schema = triage_schema()
        self._prompt_revision = hashlib.sha256(self._instructions.encode("utf-8")).hexdigest()

    async def classify(self, request: ModelRequest, stage: ModelStage) -> ModelReply:
        deployment = self._primary if stage is ModelStage.PRIMARY else self._escalation
        if not deployment:
            raise ModelCallError("escalation_not_configured")
        with _TRACER.start_as_current_span(
            "foundry.claude.classify", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("triage.item_id", str(request.item_id))
            span.set_attribute("triage.model_stage", stage.value)
            span.set_attribute("gen_ai.request.model", deployment)
            span.set_attribute("triage.prompt_revision", self._prompt_revision)
            started = perf_counter()
            try:
                response = await self._client.post(
                    "v1/messages",
                    headers={
                        "Authorization": f"Bearer {await self._token()}",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": deployment,
                        "max_tokens": 3_000,
                        "system": self._instructions,
                        "messages": [{"role": "user", "content": request.content}],
                        "output_config": {
                            "format": {"type": "json_schema", "schema": self._schema},
                        },
                    },
                )
                span.set_attribute("http.response.status_code", response.status_code)
                response.raise_for_status()
                message = _Message.model_validate_json(response.content, strict=True)
            except (httpx.HTTPError, AzureError, ValidationError):
                span.set_status(trace.StatusCode.ERROR, "claude_request_failed")
                raise ModelCallError("claude_request_failed") from None
            finally:
                span.set_attribute("triage.latency_ms", (perf_counter() - started) * 1_000)
            if message.stop_reason != "end_turn":
                span.set_status(trace.StatusCode.ERROR, "claude_response_incomplete")
                raise ModelCallError("claude_response_incomplete")
            text = [block.get("text") for block in message.content if block.get("type") == "text"]
            if len(text) != 1 or not isinstance(text[0], str) or not text[0].strip():
                span.set_status(trace.StatusCode.ERROR, "claude_text_missing")
                raise ModelCallError("claude_text_missing")
            usage = message.usage
            tokens_in = (
                usage.input_tokens
                + (usage.cache_creation_input_tokens or 0)
                + (usage.cache_read_input_tokens or 0)
            )
            span.set_attribute("gen_ai.usage.input_tokens", tokens_in)
            span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
            return ModelReply(
                text[0],
                tokens_in,
                usage.output_tokens,
                deployment,
                prompt_version=self._prompt_revision,
            )


@asynccontextmanager
async def open_claude_classifier(settings: Settings) -> AsyncIterator[ClaudeClassifier]:
    if settings.claude_base_url is None:
        raise ValueError("Claude mode requires CLAUDE_BASE_URL")
    credential = (
        ManagedIdentityCredential(client_id=settings.azure_client_id)
        if settings.azure_client_id
        else DefaultAzureCredential()
    )
    async with (
        credential,
        httpx.AsyncClient(
            base_url=str(settings.claude_base_url).rstrip("/") + "/",
            timeout=settings.model_budget_seconds,
            follow_redirects=False,
        ) as client,
    ):
        yield ClaudeClassifier(
            client,
            get_bearer_token_provider(credential, "https://ai.azure.com/.default"),
            settings.triage_model_deployment,
            settings.escalation_model_deployment if settings.enable_escalation_model else None,
        )


async def check_claude_deployments(settings: Settings, item: CanonicalItem) -> None:
    request = build_request(item, ())
    stages = (
        (ModelStage.PRIMARY, ModelStage.ESCALATION)
        if settings.enable_escalation_model
        else (ModelStage.PRIMARY,)
    )
    async with open_claude_classifier(settings) as classifier:
        for stage in stages:
            try:
                async with asyncio.timeout(settings.model_budget_seconds):
                    reply = await classifier.classify(request, stage)
                result = TriageResult.model_validate_json(reply.output)
            except ModelCallError as error:
                raise ValueError(f"Claude {stage.value} smoke test failed: {error}.") from None
            except (TimeoutError, ValidationError):
                raise ValueError(
                    f"Claude {stage.value} smoke test timed out or returned invalid triage JSON."
                ) from None
            if result.duplicate_of is not None:
                raise ValueError(f"Claude {stage.value} smoke test returned an unsupplied ticket.")
