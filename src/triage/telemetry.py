import json
import logging
import re
from functools import cache

from azure.identity import ManagedIdentityCredential
from azure.monitor.opentelemetry import configure_azure_monitor
from opentelemetry.sdk.resources import Resource

from triage.settings import Settings

_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_PHONE = re.compile(
    r"(?<!\w)(?:\+?1[\s.-]?)?(?:\([0-9]{3}\)|[0-9]{3})[\s.-][0-9]{3}[\s.-][0-9]{4}(?!\w)"
)


class EventFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = _EMAIL.sub("[email]", _PHONE.sub("[phone]", record.getMessage()))
        return json.dumps(
            {
                "level": record.levelname,
                "event": message,
                "logger": record.name,
                **{
                    name: getattr(record, name)
                    for name in (
                        "item_id",
                        "action",
                        "source",
                        "latency_ms",
                        "tokens_in",
                        "tokens_out",
                        "error_type",
                        "effect",
                        "failure",
                        "attempts",
                        "actor",
                        "audit_event",
                        "target",
                    )
                    if hasattr(record, name)
                },
            },
            default=str,
        )


@cache
def configure(component: str, connection_string: str | None, client_id: str | None) -> None:
    if connection_string:
        if not client_id:
            raise ValueError("Application Insights export requires a managed identity client ID")
        configure_azure_monitor(
            connection_string=connection_string,
            credential=ManagedIdentityCredential(client_id=client_id),
            resource=Resource.create({"service.name": f"smart-csr-{component}"}),
            instrumentation_options={
                name: {"enabled": False}
                for name in (
                    "azure_sdk",
                    "django",
                    "fastapi",
                    "flask",
                    "psycopg2",
                    "requests",
                    "urllib",
                    "urllib3",
                    "httpx",
                    "logging",
                )
            },
            enable_live_metrics=False,
            disable_offline_storage=True,
        )
    handler = logging.StreamHandler()
    handler.setFormatter(EventFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    for noisy in ("azure", "httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def start(component: str, settings: Settings) -> None:
    configure(component, settings.applicationinsights_connection_string, settings.azure_client_id)
