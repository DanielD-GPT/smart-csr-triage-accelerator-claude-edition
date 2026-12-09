import argparse
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "validate_deployment", ROOT / "scripts" / "validate_deployment.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("apply", "claude", "invalid"),
    [
        (False, False, ""),
        (True, False, ""),
        (False, True, ""),
        (True, True, ""),
        (False, True, "require approved --claude-provider-data"),
        (False, True, "Azure-hosted Claude model version 2"),
        (False, True, "must use Anthropic"),
        (False, False, "requires an Anthropic model deployment"),
    ],
)
def test_ordered_validation_uses_explicit_target_and_requires_live_passes(
    validator: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    apply: bool,
    claude: bool,
    invalid: str,
) -> None:
    monkeypatch.setenv("SERVICENOW_URL", "https://example.invalid")
    monkeypatch.setenv("SERVICENOW_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SERVICENOW_MODE", "live")
    monkeypatch.setenv("ENABLE_ESCALATION_MODEL", "false")
    monkeypatch.setenv("TRIAGE_MODEL_DEPLOYMENT", "triage-model")
    monkeypatch.setenv("FOUNDRY_DEPLOYMENT_SKU", "GlobalStandard")
    mode = "claude" if claude else "foundry"
    monkeypatch.setenv("LLM_MODE", mode)
    models = tmp_path / "models.json"
    provider = tmp_path / "claude-provider.json"
    attestation = {"organizationName": "Synthetic test", "countryCode": "US", "industry": "other"}
    model = {
        "deployment": "triage-model",
        "name": "sample-gpt",
        "version": "2026-01-01",
        "sku": "GlobalStandard",
        "capacity": 1,
    }
    if claude:
        model.update(name="claude-sonnet-5-5", version="2", format="Anthropic")
        if invalid == "Azure-hosted Claude model version 2":
            model.update(version="1")
        elif invalid == "must use Anthropic":
            model.update(format="OpenAI")
    use_attestation = (claude and not invalid.startswith("require approved")) or invalid.startswith(
        "requires an Anthropic"
    )
    if use_attestation:
        provider.write_text(json.dumps(attestation), encoding="utf-8")
    models.write_text(json.dumps([model]), encoding="utf-8")
    sub = "00000000-0000-0000-0000-000000000001"
    endpoints = {
        "FOUNDRY_PROJECT_ENDPOINT": "https://project.example.invalid",
        "SEARCH_ENDPOINT": "https://search.example.invalid",
        "KEY_VAULT_URL": "https://vault.example.invalid",
    }
    if claude:
        endpoints["CLAUDE_BASE_URL"] = "https://synthetic.services.ai.azure.com/anthropic"
    inference = {"mode": mode, "triageDeployment": "triage-model", "escalationDeployment": ""}
    calls: list[list[str]] = []

    def run(command: list[str], env: dict[str, str] | None = None) -> str:
        calls.append(command)
        if command[0:3] == ["az", "group", "show"]:
            assert sub in command
            return '{"location":"eastus2"}'
        if command[0:3] == ["az", "account", "list-locations"]:
            return '[{"name":"eastus2"}]'
        if command[0:3] == ["az", "cognitiveservices", "model"]:
            return json.dumps(
                [
                    {
                        "model": {
                            "format": model.get("format", "OpenAI"),
                            "name": model["name"],
                            "version": model["version"],
                        },
                        "skus": [{"name": model["sku"]}],
                    }
                ]
            )
        if command[0:3] == ["az", "bicep", "build-params"]:
            Path(command[-1]).write_text('{"parameters":{}}', encoding="utf-8")
        if "what-if" in command:
            assert sub in command and "approved-test-rg" in command
            params = json.loads((tmp_path / "parameters.json").read_text())["parameters"]
            assert params["modelDeployments"]["value"] == [model]
            assert params["inference"]["value"] == inference
            assert params.get("claudeProviderData") == ({"value": attestation} if claude else None)
            return '{"status":"Succeeded","changes":[]}'
        if command[0:3] == ["azd", "env", "set"]:
            if command[3] == "CSR_INFERENCE_JSON":
                assert json.loads(command[4]) == inference
            elif command[3] == "CSR_CLAUDE_PROVIDER_DATA_JSON":
                assert claude and json.loads(command[4]) == attestation
        if "get-values" in command:
            return json.dumps(endpoints | {"AZURE_RESOURCE_GROUP": "approved-test-rg"})
        if command[0:4] == ["az", "deployment", "group", "show"]:
            assert sub in command and "approved-test-rg" in command
            return '"Succeeded"'
        if "-m" in command:
            assert env is not None and env["RUN_MODE"] == "shadow" and env["RUN_LIVE_TESTS"] == "1"
            assert env["LLM_MODE"] == mode
            assert all(env[key] == url for key, url in endpoints.items())
            output = next(v for v in command if v.startswith("--junitxml=")).split("=", 1)[1]
            Path(output).write_text("<testsuite><testcase/></testsuite>", encoding="utf-8")
        return ""

    monkeypatch.setattr(validator, "run", run)
    args = argparse.Namespace(
        subscription=sub,
        resource_group="approved-test-rg",
        profile="dev",
        location=None,
        models=models,
        claude_provider_data=provider if use_attestation else None,
        secondary_region="",
        log_replica_region="",
        registry_replica_region="",
        apply=apply,
        bootstrap=apply,
        what_if_report=tmp_path / "what-if.json",
    )
    report = dict.fromkeys(validator.CHECKS, "NOT RUN")
    if invalid:
        with pytest.raises(ValueError, match=invalid):
            validator.validate(args, report, tmp_path)
        assert report[validator.CHECKS[0]] == "FAIL"
        assert all(command[0:3] != ["az", "deployment", "group"] for command in calls)
        return
    assert validator.validate(args, report, tmp_path) is apply
    assert list(report.values()) == (["PASS"] * 7 if apply else ["PASS"] * 2 + ["NOT RUN"] * 5)
    assert [command[:3] for command in calls[:5]] == [
        ["az", "group", "show"],
        ["az", "account", "list-locations"],
        ["az", "cognitiveservices", "model"],
        ["az", "bicep", "build-params"],
        ["az", "deployment", "group"],
    ]
    assert any(command[:3] == ["azd", "env", "new"] for command in calls) is apply
    assert any("CSR_CLAUDE_PROVIDER_DATA_JSON" in command for command in calls) is (
        claude and apply
    )
    assert any("scripts/create_agent.py" in command for command in calls) is (apply and not claude)
    assert any("scripts/create_search_index.py" in command for command in calls) is apply
    assert json.loads(args.what_if_report.read_text()) == {"status": "Succeeded", "changes": []}


def test_rejects_unsuccessful_preview_and_skipped_live_test(
    validator: ModuleType, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="successful result"):
        validator.check_preview({"status": "Failed"})
    with pytest.raises(ValueError, match="deletion"):
        validator.check_preview({"status": "Succeeded", "changes": [{"changeType": "Delete"}]})
    result = tmp_path / "live.xml"
    result.write_text("<testsuite><testcase><skipped/></testcase></testsuite>", encoding="utf-8")
    with pytest.raises(ValueError, match="completed live test"):
        validator.require_pass(result)
