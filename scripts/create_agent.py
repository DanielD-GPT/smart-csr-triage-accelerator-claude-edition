import argparse
import hashlib
import json

from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import (
    ModelDeployment,
    PromptAgentDefinition,
    PromptAgentDefinitionTextOptions,
    Reasoning,
    TextResponseFormatJsonSchema,
)
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

from triage.foundry import AgentPin, AgentPins
from triage.model_contract import triage_instructions, triage_schema
from triage.settings import Settings

NAME = "smart-csr-triage-agent"


def definitions(settings: Settings) -> dict[str, PromptAgentDefinition]:
    instructions = triage_instructions()
    text = PromptAgentDefinitionTextOptions(
        format=TextResponseFormatJsonSchema(
            name="triage_result",
            schema=triage_schema(),
            strict=True,
        )
    )
    agents = {
        NAME: PromptAgentDefinition(
            model=settings.triage_model_deployment,
            instructions=instructions,
            reasoning=Reasoning(effort=settings.triage_reasoning_effort),
            text=text,
        )
    }
    if settings.enable_escalation_model:
        agents[f"{NAME}-escalation"] = PromptAgentDefinition(
            model=settings.escalation_model_deployment,
            instructions=instructions,
            reasoning=Reasoning(effort=settings.escalation_reasoning_effort),
            text=text,
        )
    return agents


def revision(definition: PromptAgentDefinition) -> str:
    return hashlib.sha256(json.dumps(definition.as_dict(), sort_keys=True).encode()).hexdigest()


def preflight(project: AIProjectClient, agents: dict[str, PromptAgentDefinition], sku: str) -> None:
    for model in {agent.model for agent in agents.values()}:
        try:
            deployed = project.deployments.get(model)
        except ResourceNotFoundError:
            raise ValueError(
                f"Deployment {model!r} is missing in the target Foundry project."
            ) from None
        if not isinstance(deployed, ModelDeployment) or deployed.sku.name != sku:
            raise ValueError(f"Deployment {model!r} must use the configured Foundry SKU {sku}.")


def ensure_agent(
    project: AIProjectClient, name: str, definition: PromptAgentDefinition
) -> AgentPin:
    digest = revision(definition)
    try:
        existing = project.agents.get(name).versions.latest
    except ResourceNotFoundError:
        existing = None
    if existing is None or (existing.metadata or {}).get("release_sha256") != digest:
        existing = project.agents.create_version(
            name, definition=definition, metadata={"release_sha256": digest}, draft=False
        )
    return AgentPin(
        name=existing.name,
        version=existing.version,
        agent_id=existing.id,
        deployment=definition.model,
        prompt_revision=digest,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish versioned Foundry prompt agents.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--preflight", action="store_true", help="Check project deployment names/SKU."
    )
    mode.add_argument(
        "--apply", action="store_true", help="Publish agents and store pins in Key Vault."
    )
    args = parser.parse_args()
    settings = Settings()
    if settings.llm_mode == "claude" and (args.preflight or args.apply):
        parser.error("Claude uses direct Messages inference and does not use GPT agent pins.")
    agents = definitions(settings)
    if not (args.preflight or args.apply):
        for name, definition in agents.items():
            print(f"{name}: {definition.model}; release SHA-256 {revision(definition)}")
        return
    if settings.foundry_project_endpoint is None or (args.apply and settings.key_vault_url is None):
        parser.error("Configure FOUNDRY_PROJECT_ENDPOINT and (for --apply) KEY_VAULT_URL.")
    try:
        with (
            DefaultAzureCredential() as credential,
            AIProjectClient(str(settings.foundry_project_endpoint), credential) as project,
        ):
            preflight(project, agents, settings.foundry_deployment_sku)
            if args.preflight:
                print("Configured deployments exist and use the expected SKU.")
                return
            pins = {
                name: ensure_agent(project, name, definition) for name, definition in agents.items()
            }
            result = AgentPins(primary=pins[NAME], escalation=pins.get(f"{NAME}-escalation"))
            with SecretClient(
                vault_url=str(settings.key_vault_url), credential=credential
            ) as vault:
                try:
                    prior = vault.get_secret(settings.foundry_agent_pins_secret).value
                except ResourceNotFoundError:
                    prior = None
                payload = result.model_dump_json()
                if payload != prior:
                    vault.set_secret(settings.foundry_agent_pins_secret, payload)
            print(result.model_dump_json(indent=2))
    except (ValueError, AzureError) as error:
        if isinstance(error, AzureError):
            parser.exit(
                1, f"Azure preflight/publication failed ({type(error).__name__}). Check RBAC.\n"
            )
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
