import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from triage.models import RunMode, Score

type FieldName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class Thresholds(BaseModel):
    model_config = ConfigDict(frozen=True)
    confidence_threshold: Score = 0.85
    create_confidence_threshold: Score | None = None
    duplicate_confidence_threshold: Score | None = None
    suppress_confidence_threshold: Score = 0.95

    @property
    def create(self) -> float:
        value = self.create_confidence_threshold
        return self.confidence_threshold if value is None else value

    @property
    def duplicate(self) -> float:
        value = self.duplicate_confidence_threshold
        return self.confidence_threshold if value is None else value

    @property
    def suppress(self) -> float:
        return max(self.confidence_threshold, self.suppress_confidence_threshold)


class Settings(BaseSettings, Thresholds):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, frozen=True
    )

    run_mode: RunMode = RunMode.SHADOW
    grouping_window_seconds: Annotated[int, Field(ge=0, le=300)] = 90
    rules_path: Path = Path("config/rules.yaml")
    duplicate_window_hours: Annotated[int, Field(ge=1, le=168)] = 24
    enable_vector_dedup: bool = False
    llm_mode: Literal["fake", "foundry", "claude"] = "fake"
    triage_model_deployment: str = "gpt-6-luna"
    escalation_model_deployment: str = "gpt-6.1-sol"
    enable_escalation_model: bool = True
    triage_reasoning_effort: Literal["low", "medium", "high"] = "low"
    escalation_reasoning_effort: Literal["low", "medium", "high"] = "medium"
    model_budget_seconds: Annotated[float, Field(gt=0, le=45)] = 20
    foundry_project_endpoint: HttpUrl | None = None
    claude_base_url: HttpUrl | None = None
    key_vault_url: HttpUrl | None = None
    azure_client_id: str | None = None
    foundry_agent_pins_secret: str = "smart-csr-triage-agent-pins"
    foundry_deployment_sku: Literal["GlobalStandard", "DataZoneStandard"] = "GlobalStandard"
    search_endpoint: HttpUrl | None = None
    search_index: str = "triage-incidents-v1"
    embedding_deployment: str = "text-embedding-3-large"
    servicenow_mode: Literal["mock", "live"] = "mock"
    servicenow_url: HttpUrl | None = None
    servicenow_client_id: str | None = None
    servicenow_client_secret_name: str = "servicenow-oauth-client-secret"
    servicenow_oem_field: FieldName = "u_oem_name"
    servicenow_job_field: FieldName = "u_affected_job"
    servicenow_open_states: str = "1,2,3"
    servicenow_closed_states: str = "6,7,8"
    servicenow_page_size: Annotated[int, Field(ge=1, le=500)] = 100
    servicenow_max_pages: Annotated[int, Field(ge=2, le=1000)] = 200
    servicenow_sync_hours: Annotated[int, Field(ge=1, le=336)] = 168
    backend: Literal["local", "azure"] = "local"
    local_db: Path = Path("triage-local.sqlite3")
    model_fixture_path: Path = Path("data/sample/model_responses.json")
    servicebus_namespace: str | None = None
    servicebus_queue: str = "triage-items"
    cosmos_endpoint: HttpUrl | None = None
    cosmos_database: str = "smart-csr"
    servicenow_mapping_path: Path = Path("config/servicenow_mapping.yaml")
    review_inbox_address: str | None = None
    review_sender_address: str | None = None
    reviewer_url: HttpUrl | None = None
    reviewer_group_id: UUID | None = None
    console_viewer_group_id: UUID | None = None
    console_admin_group_id: UUID | None = None
    local_console_role: Literal["viewer", "reviewer", "admin"] = "reviewer"
    console_input_cost_per_1k: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0
    console_output_cost_per_1k: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0
    console_success_criteria: Path = Path("config/success_criteria.yaml")
    reviewer_tenant_id: UUID | None = None
    raw_storage_endpoint: HttpUrl | None = None
    intake_principal_id: UUID | None = None
    applicationinsights_connection_string: str | None = None

    @field_validator(
        "raw_storage_endpoint",
        "foundry_project_endpoint",
        "claude_base_url",
        "key_vault_url",
        "search_endpoint",
        "cosmos_endpoint",
        "reviewer_url",
    )
    @classmethod
    def https_without_credentials(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is not None and (
            url.scheme != "https" or url.username or url.password or url.query or url.fragment
        ):
            raise ValueError("Azure endpoints must use HTTPS without credentials or URL parameters")
        return url

    @field_validator("claude_base_url")
    @classmethod
    def claude_endpoint(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is not None and not (
            re.fullmatch(r"[a-z0-9][a-z0-9-]*\.services\.ai\.azure\.com", url.host or "")
            and url.port == 443
            and url.path in ("/anthropic", "/anthropic/")
        ):
            raise ValueError(
                "CLAUDE_BASE_URL must be https://<account>.services.ai.azure.com/anthropic"
            )
        return url
