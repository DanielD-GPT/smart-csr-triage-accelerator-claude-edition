import asyncio
import importlib.util
import json
import runpy
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from azure.core.exceptions import AzureError, ResourceNotFoundError

from integrations.runtime import open_state
from integrations.servicenow_write import Mapping
from triage.models import CanonicalItem
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, folder: str = "scripts") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / folder / f"{name}.py")
    assert spec and spec.loader
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize(
    ("script", "signal"),
    [
        ("create_agent", "release SHA-256"),
        ("create_search_index", "triage-incidents-v1"),
        ("validate_mapping", "Mapping check passed"),
        ("smoke_triage", '"servicenow_action": null'),
        ("seed_sample", "86a5a65f-c08b-498d-9beb-0d35047ac525"),
    ],
)
def test_offline_entrypoints_do_not_require_cloud_credentials(
    script: str,
    signal: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", [script])
    monkeypatch.setenv("LOCAL_DB", str(tmp_path / "offline.sqlite3"))
    runpy.run_path(str(ROOT / "scripts" / f"{script}.py"), run_name="__main__")
    output = capsys.readouterr().out
    assert signal in output
    if script == "seed_sample":
        from sqlite3 import connect

        with connect(tmp_path / "offline.sqlite3") as db:
            row = db.execute("SELECT id, status FROM inbox").fetchone()
        assert row == (signal, "pending")
    if script == "smoke_triage":
        assert json.loads(output)["send_review_email"] is False


def test_gpt_agent_publisher_refuses_claude_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_MODE", "claude")
    monkeypatch.setattr(sys, "argv", ["create_agent", "--apply"])
    with pytest.raises(SystemExit) as error:
        load("create_agent").main()
    assert error.value.code == 2
    assert "does not use GPT agent pins" in capsys.readouterr().err


def test_schema_regeneration_and_stale_check_share_exact_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = load("export_schemas")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["export_schemas", "--check"])
    with pytest.raises(SystemExit) as missing:
        cli.main()
    assert missing.value.code == 2
    monkeypatch.setattr(sys, "argv", ["export_schemas"])
    cli.main()
    for path in (tmp_path / "schemas").glob("*.json"):
        assert path.read_text(encoding="utf-8") == (ROOT / "schemas" / path.name).read_text(
            encoding="utf-8"
        )
    monkeypatch.setattr(sys, "argv", ["export_schemas", "--check"])
    cli.main()
    (tmp_path / "schemas" / "canonical_item.schema.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as stale:
        cli.main()
    assert stale.value.code == 2


def test_agent_pins_only_publish_when_definition_changes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load("create_agent")
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://project.example.invalid")
    monkeypatch.setenv("KEY_VAULT_URL", "https://vault.example.invalid")
    monkeypatch.setenv("ENABLE_ESCALATION_MODEL", "false")
    project, vault, credential = MagicMock(), MagicMock(), MagicMock()
    for context in (project, vault, credential):
        context.__enter__.return_value = context
    monkeypatch.setattr(cli, "DefaultAzureCredential", Mock(return_value=credential))
    monkeypatch.setattr(cli, "AIProjectClient", Mock(return_value=project))
    monkeypatch.setattr(cli, "SecretClient", Mock(return_value=vault))
    deployment = Mock(spec=cli.ModelDeployment, sku=Mock(name="configured"))
    deployment.sku.name = Settings(_env_file=None).foundry_deployment_sku
    project.deployments.get.return_value = deployment
    monkeypatch.setattr(sys, "argv", ["create_agent", "--preflight"])
    cli.main()
    assert "expected SKU" in capsys.readouterr().out
    project.agents.create_version.assert_not_called()
    project.agents.get.side_effect = ResourceNotFoundError
    vault.get_secret.side_effect = ResourceNotFoundError
    version = Mock(id="fixture:1", version="1", metadata={})
    version.name = cli.NAME
    project.agents.create_version.return_value = version
    monkeypatch.setattr(sys, "argv", ["create_agent", "--apply"])
    cli.main()
    payload = vault.set_secret.call_args.args[1]
    pin = json.loads(payload)["primary"]
    assert pin["agent_id"] == "fixture:1" and pin["version"] == "1"
    assert project.agents.create_version.call_args.kwargs["draft"] is False
    version.metadata = {"release_sha256": pin["prompt_revision"]}
    project.agents.get.side_effect = None
    project.agents.get.return_value = Mock(versions=Mock(latest=version))
    vault.get_secret.side_effect = None
    vault.get_secret.return_value = Mock(value=payload)
    cli.main()
    assert project.agents.create_version.call_count == vault.set_secret.call_count == 1
    deployment.sku.name = "Wrong"
    with pytest.raises(SystemExit) as wrong:
        cli.main()
    assert wrong.value.code == 1 and "SKU" in capsys.readouterr().err
    project.deployments.get.side_effect = ResourceNotFoundError
    with pytest.raises(SystemExit):
        cli.main()
    assert "is missing" in capsys.readouterr().err
    project.deployments.get.side_effect = AzureError("secret detail")
    with pytest.raises(SystemExit):
        cli.main()
    message = capsys.readouterr().err
    assert "Check RBAC" in message and "secret detail" not in message


def test_search_index_apply_targets_explicit_endpoint_and_disallows_downtime(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load("create_search_index")
    index = AsyncMock()
    index.__aenter__.return_value = index
    index.create_or_update_index.return_value = Mock()
    index.create_or_update_index.return_value.name = "test-index"
    identity = AsyncMock()
    identity.__aenter__.return_value = identity
    constructor = Mock(return_value=index)
    monkeypatch.setattr(cli, "SearchIndexClient", constructor)
    monkeypatch.setattr(cli, "DefaultAzureCredential", Mock(return_value=identity))
    monkeypatch.setattr(sys, "argv", ["search_index", "--apply"])
    monkeypatch.delenv("SEARCH_ENDPOINT", raising=False)
    with pytest.raises(SystemExit) as missing:
        asyncio.run(cli.main())
    assert missing.value.code == 2
    constructor.assert_not_called()
    monkeypatch.setenv("SEARCH_ENDPOINT", "https://search.example.invalid")
    monkeypatch.setenv("SEARCH_INDEX", "test-index")
    asyncio.run(cli.main())
    assert constructor.call_args.kwargs["endpoint"] == "https://search.example.invalid/"
    assert index.create_or_update_index.await_args.args[0].name == "test-index"
    assert index.create_or_update_index.await_args.kwargs["allow_index_downtime"] is False
    assert capsys.readouterr().out.strip() == "test-index"


def test_live_mapping_validation_rejects_missing_choice_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = load("validate_mapping")
    monkeypatch.setattr(sys, "argv", ["validate_mapping", "--live"])
    with pytest.raises(SystemExit, match="requires SERVICENOW_MODE"):
        asyncio.run(cli.main())
    monkeypatch.setenv("SERVICENOW_MODE", "live")
    mapping = Mapping.load(ROOT / "config/servicenow_mapping.yaml")
    request = AsyncMock(
        side_effect=[
            httpx.Response(200, json={"result": [{"value": v} for v in mapping.category.values()]}),
            httpx.Response(
                200, json={"result": [{"value": v} for v in mapping.subcategory.values()]}
            ),
            httpx.Response(200, json={"result": []}),
        ]
    )

    @asynccontextmanager
    async def open_service(_: Settings) -> AsyncIterator[Mock]:
        yield Mock(headers=AsyncMock(return_value={}), request=request)

    monkeypatch.setattr(cli, "open_servicenow", open_service)
    asyncio.run(cli.main())
    assert request.await_count == 2
    assert all(call.args[0] == "GET" for call in request.await_args_list)
    with pytest.raises(SystemExit, match="Unverified ServiceNow category"):
        asyncio.run(cli.main())


def test_promotion_export_never_contains_customer_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    alert: CanonicalItem,
) -> None:
    from triage.models import Action, PolicyDecision, RunMode
    from triage.records import DecisionRecord, Review

    cli = load("promote_examples")
    path = tmp_path / "examples.jsonl"
    monkeypatch.setenv("LOCAL_DB", str(tmp_path / "data.sqlite3"))
    monkeypatch.setattr(sys, "argv", ["promote", "--out", str(path)])

    async def verify() -> None:
        async with open_state(Settings()) as store:
            await store.insert(
                DecisionRecord(
                    item=alert,
                    decision=PolicyDecision(
                        policy_action=Action.CREATE, requires_review=False, reason="fixture"
                    ),
                    run_mode=RunMode.SHADOW,
                    rules_version="test",
                    rule_matched=None,
                    review=Review(
                        verdict="correct",
                        reviewer="fixture",
                        reason="free text",
                        approved=True,
                        reviewed_at=alert.received_utc,
                        prior_action=Action.REVIEW,
                    ),
                    proposed_servicenow_payload={"priority": "3", "description": "free text"},
                )
            )
        await cli.main()

    asyncio.run(verify())
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["labels"] == {"priority": "3"}
    assert row["prior_action"] == "review"
    assert "free text" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("negative", [False, True])
def test_replay_cli_reports_confusion_matrix_and_fails_false_labels(
    negative: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = json.loads((ROOT / "data/eval/labeled_set.sample.json").read_bytes())
    if negative:
        cases[0]["expected"] = "suppress"
        cases[1]["p1"] = False
        cases[0]["p1"] = False
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(cases), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["replay", "--cases", str(labels), "--out", str(tmp_path)])
    if negative:
        with pytest.raises(SystemExit) as fail:
            runpy.run_path(str(ROOT / "eval/replay.py"), run_name="__main__")
        assert fail.value.code == 1
    else:
        runpy.run_path(str(ROOT / "eval/replay.py"), run_name="__main__")
    lines = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "Confusion matrix" in lines and ("Passed" in lines) is not negative
    assert len(json.loads((tmp_path / "observations.json").read_bytes())) == 20
