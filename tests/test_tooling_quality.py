import asyncio
import json
import os
import runpy
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from azure.cosmos.exceptions import CosmosAccessConditionFailedError
from test_cli_quality import ROOT, load


def test_coverage_gate_fails_exact_percentages_without_rounding_or_missing_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load("coverage_gate")
    path = tmp_path / "coverage.json"
    data: dict[str, object] = {"meta": {"branch_coverage": False}, "files": {}}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="must contain branch"):
        cli.report(path)
    stats = {
        "covered_lines": 100,
        "num_statements": 100,
        "covered_branches": 80,
        "num_branches": 100,
    }
    indexed = {
        f"src/{name}/test.py": {
            "summary": stats,
            "missing_lines": [20],
            "missing_branches": [[20, 22]],
        }
        for name in ("integrations", "reviewer_app", "jobs")
    }
    indexed["src\\triage\\policy.py"] = {
        "summary": stats | {"covered_lines": 99, "covered_branches": 99},
        "missing_lines": [7],
        "missing_branches": [[5, 7]],
    }
    data = {"meta": {"branch_coverage": True}, "files": indexed}
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["coverage_gate", str(path)])
    with pytest.raises(SystemExit, match="line coverage must be 100%"):
        cli.main()
    assert "missing lines: 7" in capsys.readouterr().out
    indexed["src\\triage\\policy.py"]["summary"] = stats | {"covered_branches": 100}
    path.write_text(json.dumps(data), encoding="utf-8")
    runpy.run_path(str(ROOT / "scripts" / "coverage_gate.py"), run_name="__main__")
    assert "branches 100.00%" in capsys.readouterr().out
    baseline = {scope: [100, 100, 100, 100] for scope in cli.SCOPES}
    regressed = cli.report(path, baseline)
    assert "repository branch coverage regressed below the committed baseline" in regressed
    assert "policy.py branch coverage regressed below the committed baseline" not in regressed
    data["files"] = {}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert len(cli.report(path)) == 7


def test_coverage_verifier_stops_before_gate_for_failed_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = load("verify_coverage")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    command = Mock()
    monkeypatch.setattr(subprocess, "run", command)
    cli.main()
    assert [call.args[0][1:3] for call in command.call_args_list] == [
        ["-m", "coverage"],
        ["-m", "coverage"],
        [
            str(tmp_path / "scripts" / "coverage_gate.py"),
            str(tmp_path / "reports" / "coverage.json"),
        ],
    ]
    assert command.call_args.args[0][-2:] == [
        "--baseline",
        str(tmp_path / "config" / "coverage_baseline.json"),
    ]
    command.reset_mock(side_effect=True)
    command.side_effect = subprocess.CalledProcessError(1, ["pytest"])
    with pytest.raises(subprocess.CalledProcessError):
        cli.main()
    assert command.call_count == 1


def test_mutation_threshold_fails_with_survivors_and_timeouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load("run_mutation")
    monkeypatch.setattr(sys, "argv", ["run_mutation", "--out", str(tmp_path)])
    mutation = Mock(return_value=Counter(killed=94, survived=1, timeout=5))
    monkeypatch.setattr(cli, "mutate", mutation)
    cli.main()
    assert "94.00%" in capsys.readouterr().out
    mutation.return_value = Counter(killed=84, survived=6, timeout=10)
    with pytest.raises(SystemExit) as below:
        cli.main()
    assert below.value.code == 1
    assert "84.00%" in capsys.readouterr().out


def test_backfill_preview_and_apply_preserve_ttl_and_fail_on_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    alert: object,
) -> None:
    from triage.models import Action, CanonicalItem, PolicyDecision, RunMode
    from triage.records import DecisionRecord

    assert isinstance(alert, CanonicalItem)
    cli = load("backfill_console")
    monkeypatch.setenv("BACKEND", "azure")
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://cosmos.example.invalid")
    monkeypatch.setattr(cli, "time", lambda: 100.0)
    doc = DecisionRecord(
        item=alert,
        decision=PolicyDecision(
            policy_action=Action.SUPPRESS, requires_review=False, reason="fixture"
        ),
        run_mode=RunMode.SHADOW,
        rules_version="test",
        rule_matched=None,
    )
    day = doc.received_date
    row: dict[str, object] = {
        "id": str(alert.item_id),
        "payload": doc.model_dump_json(),
        "_ts": 90,
        "_etag": "etag",
        "ttl": 200,
    }

    async def documents() -> object:
        for ttl in (200, 9, -1):
            yield row | {"ttl": ttl}

    decisions = Mock(
        query_items=Mock(side_effect=lambda *a, **k: documents()),
        patch_item=AsyncMock(side_effect=[Mock(), CosmosAccessConditionFailedError]),
    )
    db = Mock(get_container_client=Mock(return_value=decisions))
    client, identity = AsyncMock(), AsyncMock()
    client.__aenter__.return_value = client
    client.get_database_client = Mock(return_value=db)
    monkeypatch.setattr(cli, "credential", Mock(return_value=identity))
    monkeypatch.setattr(cli, "CosmosClient", Mock(return_value=client))
    monkeypatch.setattr(sys, "argv", ["backfill", day])
    asyncio.run(cli.main())
    decisions.patch_item.assert_not_awaited()
    assert "matched=3, updated=0" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["backfill", day, "--apply"])
    with pytest.raises(SystemExit, match="concurrently"):
        asyncio.run(cli.main())
    assert decisions.patch_item.await_count == 2
    assert [c.args[2][1]["value"] for c in decisions.patch_item.await_args_list] == [190, -1]
    assert "updated=1, expired=1, conflicts=1" in capsys.readouterr().out


def test_go_live_cli_rejects_missing_dates_and_publishes_only_matching_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from integrations.sqlite_state import SQLiteState

    cli = load("check_go_live")
    data = tmp_path / "reports"
    data.mkdir()
    day = date(2026, 10, 12).isoformat()
    database = tmp_path / "gate.sqlite3"
    monkeypatch.setenv("LOCAL_DB", str(database))
    report = data / f"{day}.json"
    evidence = {
        "validation_day": day,
        "human_verified": True,
        "false_suppressions": 0,
        "metrics": {},
    }
    report.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["check_go_live", str(data), "--last-day", day, "--publish-metrics"]
    )
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code == 1 and "missing or invalid" in capsys.readouterr().out
    stored = asyncio.run(SQLiteState(database).load_doc("metrics", "verified", day))
    assert stored and stored["validation_day"] == day
    report.write_text(json.dumps(evidence | {"validation_day": "2026-10-11"}), encoding="utf-8")
    with pytest.raises(ValueError, match="validation-day mismatch"):
        cli.main()


def test_http_smoke_waits_for_durable_records_and_checks_both_views(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = load("http_smoke")
    decision_seen = 0
    verify = True
    calls = []

    def endpoint(request: httpx.Request) -> httpx.Response:
        nonlocal decision_seen
        path = request.url.path
        calls.append(path)
        if request.method == "POST":
            return httpx.Response(202, json={"item_id": "test-item"})
        if path.startswith("/review/items"):
            decision_seen += 1
            if decision_seen == 1:
                return httpx.Response(404)
            return httpx.Response(
                200, text="Would have: created incident deterministic_p1 Synthetic input only"
            )
        if path.startswith("/console/items/"):
            text = "Would have: created incident"
            return httpx.Response(200, text=text if verify else text + " Synthetic input only")
        return httpx.Response(200)

    factory = httpx.Client
    monkeypatch.setattr(
        cli, "httpx", Mock(Client=lambda **k: factory(transport=httpx.MockTransport(endpoint), **k))
    )
    monkeypatch.setattr(cli, "sleep", Mock())
    monkeypatch.setattr(sys, "argv", ["http_smoke"])
    cli.main()
    assert "-item" in " ".join(calls) and decision_seen == 2
    assert {"/console", "/review", "/console/reconciliation"}.issubset(calls)
    assert "smoke passed" in capsys.readouterr().out
    verify = False
    with pytest.raises(SystemExit, match="redaction"):
        cli.main()


@pytest.mark.parametrize("role", ["test", "lint"])
def test_task_cli_dispatches_from_project_venv(
    role: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = ROOT / "tasks.py"
    monkeypatch.setattr(sys, "argv", ["tasks", role])
    runner = Mock()
    monkeypatch.setattr(subprocess, "run", runner)
    runpy.run_path(str(path), run_name="__main__")
    args = [call.args[0] for call in runner.call_args_list]
    assert all(Path(command[0]).resolve() == Path(sys.executable).resolve() for command in args)
    assert len(args) == (1 if role == "test" else 4)
    assert any("verify_coverage.py" in " ".join(c) for c in args) is (role == "test")
    monkeypatch.setattr(sys, "prefix", os.devnull)
    with pytest.raises(SystemExit) as unsafe:
        runpy.run_path(str(path), run_name="__main__")
    assert unsafe.value.code == 2
