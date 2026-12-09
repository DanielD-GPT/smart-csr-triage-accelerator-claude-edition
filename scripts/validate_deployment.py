import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID, uuid4
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from triage.models import RunMode
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
CHECKS = (
    "model and region preflight",
    "resource-group what-if",
    "azd provision",
    "post-provision checks",
    "Foundry live",
    "AI Search live",
    "ServiceNow live",
)


class ModelDeployment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deployment: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    name: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    version: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    sku: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    capacity: int = Field(ge=1)
    format: Literal["OpenAI", "Anthropic"] = "OpenAI"


class ClaudeProviderData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)
    organizationName: str = Field(min_length=1)
    countryCode: str = Field(pattern=r"^[A-Z]{2}$")
    industry: Literal[
        "technology",
        "finance",
        "healthcare",
        "education",
        "retail",
        "manufacturing",
        "government",
        "media",
        "other",
    ]


def run(args: list[str], env: dict[str, str] | None = None) -> str:
    executable = shutil.which(args[0])
    if executable is None:
        raise FileNotFoundError(f"Command not found: {args[0]}")
    settings = None if env is None else os.environ | env
    return subprocess.run(
        [executable, *args[1:]],
        check=True,
        cwd=ROOT,
        env=settings,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=3600,
    ).stdout


def catalog_check(catalog: object, models: list[ModelDeployment]) -> None:
    if not isinstance(catalog, list) or not catalog:
        raise ValueError("The regional model catalog is empty or invalid.")
    for model in models:
        found = False
        for entry in catalog:
            if not isinstance(entry, dict):
                continue
            properties = entry.get("model", entry)
            if not isinstance(properties, dict) or (
                properties.get("name"),
                properties.get("version"),
                properties.get("format"),
            ) != (model.name, model.version, model.format):
                continue
            skus = entry.get("skus", properties.get("skus", [])) or []
            if any(isinstance(sku, dict) and sku.get("name") == model.sku for sku in skus):
                found = True
                break
        if not found:
            raise ValueError(
                f"{model.name} {model.version} ({model.sku}) is absent from the region."
            )


def check_preview(result: object) -> None:
    if not isinstance(result, dict) or result.get("status") != "Succeeded":
        raise ValueError("Azure what-if did not return a successful result.")
    changes = result.get("changes")
    if not isinstance(changes, list) or any(
        not isinstance(change, dict) or change.get("changeType") in (None, "Delete", "Unsupported")
        for change in changes
    ):
        raise ValueError("Azure what-if contains a deletion or an unsupported change.")


def require_pass(xml: Path) -> None:
    root = ElementTree.parse(xml).getroot()
    cases = root.findall(".//testcase")
    if len(cases) != 1 or any(
        cases[0].find(k) is not None for k in ("skipped", "failure", "error")
    ):
        raise ValueError(
            "Expected exactly one completed live test with no skip, error, or failure."
        )


def validate(args: argparse.Namespace, report: dict[str, str], temp: Path) -> bool:
    def step(name: str, action: Callable[[], None]) -> None:
        try:
            action()
        except (ValueError, KeyError, OSError, subprocess.SubprocessError, ElementTree.ParseError):
            report[name] = "FAIL"
            print(f"FAIL: {name}", file=sys.stderr)
            raise
        report[name] = "PASS"
        print(f"PASS: {name}", flush=True)

    sub = str(UUID(args.subscription))
    rg: str = args.resource_group
    if not re.fullmatch(r"[a-zA-Z0-9_().-]{1,90}", rg) or rg.endswith("."):
        raise ValueError("Invalid resource group name.")

    def az_json(*command: str) -> object:
        return json.loads(run(["az", *command, "--subscription", sub, "--output", "json"]))

    params_file = temp / "parameters.json"
    location = ""
    group_location = ""
    models: list[ModelDeployment] = []
    endpoints: dict[str, str] = {}
    settings = Settings(_env_file=None)
    claude = settings.llm_mode == "claude"
    inference = {
        "mode": "claude" if claude else "foundry",
        "triageDeployment": settings.triage_model_deployment,
        "escalationDeployment": (
            settings.escalation_model_deployment if settings.enable_escalation_model else ""
        ),
    }
    provider_data: ClaudeProviderData | None = None

    def model_parameters() -> list[dict[str, object]]:
        return [model.model_dump(exclude_defaults=True) for model in models]

    azd_env = f"csr-validate-{args.profile}-{uuid4().hex[:8]}"
    azd_process = {"AZURE_DEV_USER_AGENT": "microsoft_foundry_skill"}
    regions = {
        "secondaryRegion": args.secondary_region,
        "logReplicaRegion": args.log_replica_region,
        "registryReplicaRegion": args.registry_replica_region,
    }

    def preflight() -> None:
        nonlocal group_location, location, models, provider_data
        group = az_json("group", "show", "--resource-group", rg)
        if not isinstance(group, dict) or not isinstance(group.get("location"), str):
            raise ValueError("Could not verify the supplied resource group and location.")
        group_location = group["location"]
        location = args.location or group_location
        if not all(re.fullmatch(r"[a-z0-9]+", code) for code in (location, group_location)):
            raise ValueError("Use the Azure region code, such as eastus2.")
        known = az_json("account", "list-locations")
        if not isinstance(known, list):
            raise ValueError("Unexpected Azure region catalog.")
        region_codes = {item["name"] for item in known if isinstance(item, dict) and "name" in item}
        if location not in region_codes or any(
            r and (r == location or r not in region_codes) for r in regions.values()
        ):
            raise ValueError(
                "Supply supported region codes; replicas must be in a different region."
            )
        models = TypeAdapter(list[ModelDeployment]).validate_json(args.models.read_bytes())
        chosen = {model.deployment: model for model in models}
        needed = {settings.triage_model_deployment}
        if settings.enable_escalation_model:
            needed.add(settings.escalation_model_deployment)
        if len(chosen) != len(models) or not needed.issubset(chosen):
            raise ValueError(
                "Supply unique deployments including the configured triage and escalation."
            )
        if any(chosen[name].sku != settings.foundry_deployment_sku for name in needed):
            raise ValueError("Deployment SKUs do not match FOUNDRY_DEPLOYMENT_SKU.")
        expected_format = "Anthropic" if claude else "OpenAI"
        if any(chosen[name].format != expected_format for name in needed):
            raise ValueError(
                f"The configured triage and escalation models must use {expected_format}."
            )
        anthropic = [model for model in models if model.format == "Anthropic"]
        if anthropic:
            if args.claude_provider_data is None:
                raise ValueError("Anthropic deployments require approved --claude-provider-data.")
            if any(model.version != "2" for model in anthropic):
                raise ValueError(
                    "Use the Azure-hosted Claude model version 2 for this accelerator."
                )
            provider_data = ClaudeProviderData.model_validate_json(
                args.claude_provider_data.read_bytes()
            )
        elif args.claude_provider_data is not None:
            raise ValueError("--claude-provider-data requires an Anthropic model deployment.")
        catalog_check(az_json("cognitiveservices", "model", "list", "--location", location), models)
        if args.apply and (
            settings.servicenow_mode != "live"
            or not settings.servicenow_url
            or settings.servicenow_url.scheme != "https"
            or not settings.servicenow_client_id
        ):
            raise ValueError(
                "--apply requires live ServiceNow HTTPS URL and OAuth client ID for verification."
            )

    def preview() -> None:
        base = temp / "base.json"
        run(
            [
                "az",
                "bicep",
                "build-params",
                "--file",
                f"infra/main.{args.profile}.bicepparam",
                "--outfile",
                str(base),
            ]
        )
        payload = json.loads(base.read_text(encoding="utf-8-sig"))
        parameters = payload["parameters"]
        parameters.update({key: {"value": value} for key, value in regions.items()})
        parameters.update(
            {
                "location": {"value": location},
                "tags": {"value": {"azd-env-name": azd_env}},
                "modelDeployments": {"value": model_parameters()},
                "inference": {"value": inference},
            }
        )
        if provider_data is not None:
            parameters["claudeProviderData"] = {"value": provider_data.model_dump()}
        params_file.write_text(json.dumps(payload), encoding="utf-8")
        result = az_json(
            "deployment",
            "group",
            "what-if",
            "--resource-group",
            rg,
            "--template-file",
            "infra/main.bicep",
            "--parameters",
            f"@{params_file}",
            "--no-pretty-print",
        )
        if args.what_if_report:
            args.what_if_report.parent.mkdir(parents=True, exist_ok=True)
            args.what_if_report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        check_preview(result)

    def provision() -> None:
        run(
            [
                "azd",
                "env",
                "new",
                azd_env,
                "--subscription",
                sub,
                "--location",
                location,
                "--no-prompt",
            ],
            azd_process,
        )
        values = {
            "CSR_RESOURCE_GROUP": rg,
            "CSR_RESOURCE_GROUP_LOCATION": group_location,
            "CSR_PROFILE": args.profile,
            "CSR_MODEL_DEPLOYMENTS_JSON": json.dumps(model_parameters()),
            "CSR_INFERENCE_JSON": json.dumps(inference),
            "CSR_SECONDARY_REGION": args.secondary_region,
            "CSR_LOG_REPLICA_REGION": args.log_replica_region,
            "CSR_REGISTRY_REPLICA_REGION": args.registry_replica_region,
        }
        if provider_data is not None:
            values["CSR_CLAUDE_PROVIDER_DATA_JSON"] = provider_data.model_dump_json()
        for key, value in values.items():
            run(
                ["azd", "env", "set", key, value, "--environment", azd_env, "--no-prompt"],
                azd_process,
            )
        print(f"Provisioning from azd environment {azd_env}.", flush=True)
        run(["azd", "provision", "--environment", azd_env, "--no-prompt"], azd_process)

    def post() -> None:
        state = az_json(
            "deployment",
            "group",
            "show",
            "--resource-group",
            rg,
            "--name",
            f"smart-csr-{azd_env}",
            "--query",
            "properties.provisioningState",
        )
        if state != "Succeeded":
            raise ValueError("The resource-group foundation deployment did not succeed.")
        docs = json.loads(
            run(
                ["azd", "env", "get-values", "--environment", azd_env, "--output", "json"],
                azd_process,
            )
        )
        if not isinstance(docs, dict):
            raise ValueError("azd returned invalid provisioning outputs.")
        if docs.get("AZURE_RESOURCE_GROUP", "").lower() != rg.lower():
            raise ValueError("azd reported a different resource group.")
        required = ["FOUNDRY_PROJECT_ENDPOINT", "SEARCH_ENDPOINT", "KEY_VAULT_URL"]
        if claude:
            required.append("CLAUDE_BASE_URL")
        for key in required:
            value = docs.get(key)
            if not isinstance(value, str) or not value.startswith("https://"):
                raise ValueError(f"Missing or invalid provisioning output: {key}")
            endpoints[key] = value
        endpoints.update(
            {
                "RUN_MODE": "shadow",
                "SEARCH_INDEX": settings.search_index,
                "LLM_MODE": inference["mode"],
            }
        )
        if not claude:
            run([sys.executable, "scripts/create_agent.py", "--preflight"], endpoints)
        if args.bootstrap:
            run([sys.executable, "scripts/create_search_index.py", "--apply"], endpoints)
            if not claude:
                run([sys.executable, "scripts/create_agent.py", "--apply"], endpoints)

    step(CHECKS[0], preflight)
    step(CHECKS[1], preview)
    if not args.apply:
        return False
    step(CHECKS[2], provision)
    step(CHECKS[3], post)
    failed = False
    for name, test in zip(CHECKS[4:], ("foundry", "search", "servicenow"), strict=True):
        xml = temp / f"{test}.xml"

        def verify(test: str = test, xml: Path = xml) -> None:
            run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--no-cov",
                    "-m",
                    "live",
                    f"tests/test_live.py::test_{test}_live",
                    f"--junitxml={xml}",
                ],
                endpoints | {"RUN_LIVE_TESTS": "1"},
            )
            require_pass(xml)

        try:
            step(name, verify)
        except (ValueError, OSError, subprocess.SubprocessError, ElementTree.ParseError):
            failed = True
    if failed:
        raise ValueError("One or more live checks failed or skipped; review the per-test results.")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Preview or provision an Azure shadow foundation and test it."
    )
    parser.add_argument("--subscription", required=True, help="Approved subscription GUID.")
    parser.add_argument("--resource-group", required=True, help="Existing approved resource group.")
    parser.add_argument("--profile", required=True, choices=["dev", "prod"])
    parser.add_argument(
        "--models", required=True, type=Path, help="JSON array of approved model deployments."
    )
    parser.add_argument(
        "--claude-provider-data", type=Path, help="Approved Anthropic Marketplace attestation JSON."
    )
    parser.add_argument("--location")
    parser.add_argument("--secondary-region", default="")
    parser.add_argument("--log-replica-region", default="")
    parser.add_argument("--registry-replica-region", default="")
    parser.add_argument(
        "--apply", action="store_true", help="Explicitly opt in to billable Azure provision."
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Apply Search schema and publish GPT agent pins, if used.",
    )
    parser.add_argument("--report", type=Path, default=ROOT / "reports/deployment-validation.json")
    parser.add_argument("--what-if-report", type=Path, help="Optional raw provider what-if output.")
    args = parser.parse_args()
    if args.bootstrap and not args.apply:
        parser.error("--bootstrap requires --apply.")
    if args.what_if_report and args.what_if_report.resolve() == args.report.resolve():
        parser.error("--what-if-report and --report must use different paths.")
    if sys.version_info[:2] != (3, 12) or Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        parser.error("Use this project's isolated Python 3.12 virtual environment.")
    if Settings(_env_file=None).run_mode is not RunMode.SHADOW:
        parser.error("The validator only supports shadow mode.")
    report = dict.fromkeys(CHECKS, "NOT RUN")
    status = "FAIL"
    try:
        with TemporaryDirectory() as output:
            status = "PASS" if validate(args, report, Path(output)) else "PREVIEW ONLY"
    except subprocess.CalledProcessError as error:
        print(f"Command exited with code {error.returncode}; see the failed step.", file=sys.stderr)
    except (
        ValueError,
        KeyError,
        OSError,
        subprocess.TimeoutExpired,
        ElementTree.ParseError,
    ) as error:
        print(str(error), file=sys.stderr)
    finally:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        summary = {"status": status, "profile": args.profile, "checks": report}
        args.report.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2))
    if status == "FAIL":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
