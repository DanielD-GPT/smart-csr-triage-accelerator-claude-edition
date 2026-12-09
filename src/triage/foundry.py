from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated

from azure.ai.projects.aio import AIProjectClient
from azure.core.exceptions import AzureError
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
from azure.keyvault.secrets.aio import SecretClient
from openai import AsyncOpenAI, OpenAIError
from opentelemetry import trace
from pydantic import StringConstraints

from triage.llm import ModelCallError, ModelReply, ModelRequest, ModelStage
from triage.models import Contract
from triage.settings import Settings

_TRACER = trace.get_tracer(__name__)


class AgentPin(Contract):
    name: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$")]
    version: Annotated[str, StringConstraints(min_length=1)]
    agent_id: Annotated[str, StringConstraints(min_length=1)]
    deployment: Annotated[str, StringConstraints(min_length=1)]
    prompt_revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class AgentPins(Contract):
    primary: AgentPin
    escalation: AgentPin | None

    def verify_deployments(self, settings: Settings) -> None:
        if self.primary.deployment != settings.triage_model_deployment:
            raise ValueError("primary agent pin does not match TRIAGE_MODEL_DEPLOYMENT")
        if settings.enable_escalation_model and (
            self.escalation is None
            or self.escalation.deployment != settings.escalation_model_deployment
        ):
            raise ValueError("escalation agent pin does not match ESCALATION_MODEL_DEPLOYMENT")


class FoundryClassifier:
    def __init__(self, client: AsyncOpenAI, pins: AgentPins) -> None:
        self._client = client
        self._pins = pins

    async def classify(self, request: ModelRequest, stage: ModelStage) -> ModelReply:
        pin = self._pins.primary if stage is ModelStage.PRIMARY else self._pins.escalation
        if pin is None:
            raise ModelCallError("escalation_not_configured")
        with _TRACER.start_as_current_span(
            "foundry.triage.classify", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("triage.item_id", str(request.item_id))
            span.set_attribute("triage.model_stage", stage.value)
            span.set_attribute("gen_ai.request.model", pin.deployment)
            span.set_attribute("triage.agent_id", pin.agent_id)
            span.set_attribute("triage.prompt_revision", pin.prompt_revision)
            started = perf_counter()
            try:
                # VERIFY: Confirm the selected deployment honors version pinning and store=False.
                response = await self._client.responses.create(
                    input=request.content,
                    store=False,
                    max_output_tokens=3_000,
                    extra_body={
                        "agent_reference": {
                            "type": "agent_reference",
                            "name": pin.name,
                            "version": pin.version,
                        }
                    },
                )
            except (OpenAIError, AzureError):
                span.set_status(trace.StatusCode.ERROR, "foundry_request_failed")
                raise ModelCallError("foundry_request_failed") from None
            finally:
                span.set_attribute("triage.latency_ms", (perf_counter() - started) * 1_000)
            if response.status != "completed":
                span.set_status(trace.StatusCode.ERROR, "foundry_response_incomplete")
                raise ModelCallError("foundry_response_incomplete")
            usage = response.usage
            tokens_in = usage.input_tokens if usage else 0
            tokens_out = usage.output_tokens if usage else 0
            span.set_attribute("gen_ai.usage.input_tokens", tokens_in)
            span.set_attribute("gen_ai.usage.output_tokens", tokens_out)
            return ModelReply(
                response.output_text,
                tokens_in,
                tokens_out,
                pin.deployment,
                pin.version,
                pin.prompt_revision,
            )


@asynccontextmanager
async def open_foundry_classifier(settings: Settings) -> AsyncIterator[FoundryClassifier]:
    if settings.foundry_project_endpoint is None or settings.key_vault_url is None:
        raise ValueError("Foundry mode requires FOUNDRY_PROJECT_ENDPOINT and KEY_VAULT_URL")
    credential = (
        ManagedIdentityCredential(client_id=settings.azure_client_id)
        if settings.azure_client_id
        else DefaultAzureCredential()
    )
    async with (
        credential,
        SecretClient(vault_url=str(settings.key_vault_url), credential=credential) as vault,
        AIProjectClient(
            endpoint=str(settings.foundry_project_endpoint), credential=credential
        ) as project,
        project.get_openai_client(max_retries=0) as client,
    ):
        secret = await vault.get_secret(settings.foundry_agent_pins_secret)
        if not secret.value:
            raise ValueError("Foundry agent pin secret is missing or empty")
        pins = AgentPins.model_validate_json(secret.value)
        pins.verify_deployments(settings)
        yield FoundryClassifier(client, pins)
