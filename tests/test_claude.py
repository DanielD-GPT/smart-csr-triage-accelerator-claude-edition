import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError
from pydantic import ValidationError

from integrations.runtime import open_inbox, open_state
from jobs.run_worker import run
from triage import claude
from triage.claude import ClaudeClassifier, check_claude_deployments, open_claude_classifier
from triage.llm import ModelCallError, ModelReply, ModelStage, build_request, classify_item
from triage.models import Action, CanonicalItem, TriageResult
from triage.policy import decide, route
from triage.rules import RuleEngine
from triage.settings import Settings

BASE_URL = "https://synthetic-csr.services.ai.azure.com/anthropic"
ROOT = Path(__file__).resolve().parents[1]


def message(output: str, **overrides: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [{"type": "text", "text": output}],
            "usage": {
                "input_tokens": 43,
                "output_tokens": 15,
                "cache_read_input_tokens": 5,
                "cache_creation_input_tokens": 2,
            },
            "stop_reason": "end_turn",
            **overrides,
        },
    )


def test_claude_messages_retry_and_escalation_share_contract(
    alert: CanonicalItem, valid_result: TriageResult
) -> None:
    uncertain = valid_result.model_copy(
        update={"confidence": valid_result.confidence.model_copy(update={"overall": 0.6})}
    )
    outputs = iter(["{invalid", uncertain.model_dump_json(), valid_result.model_dump_json()])
    bodies: list[dict[str, Any]] = []
    request_for_item = build_request(alert, ())

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}/v1/messages"
        assert request.headers["Authorization"] == "Bearer fake-entra-token"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content)
        assert body["messages"] == [{"role": "user", "content": request_for_item.content}]
        assert "agent_reference" not in body and "store" not in body
        wire = body["output_config"]["format"]
        assert wire["type"] == "json_schema"
        schema = wire["schema"]
        assert schema["required"] == list(TriageResult.model_fields)
        assert schema["additionalProperties"] is False
        assert schema["$defs"]["Score"] == {"type": "number"}
        assert alert.subject not in body["system"]
        assert body["system"].endswith(
            (ROOT / "data/examples/triage_examples.md").read_text(encoding="utf-8").strip()
        )
        bodies.append(body)
        return message(next(outputs))

    async def verify() -> None:
        async with httpx.AsyncClient(
            base_url=BASE_URL, transport=httpx.MockTransport(reply)
        ) as client:
            classifier = ClaudeClassifier(
                client, AsyncMock(return_value="fake-entra-token"), "csr-sonnet", "csr-opus"
            )
            outcome = await classify_item(alert, (), classifier, Settings(_env_file=None))
        assert outcome.result == valid_result and outcome.escalated and outcome.attempts == 3
        assert [body["model"] for body in bodies] == ["csr-sonnet", "csr-sonnet", "csr-opus"]
        assert outcome.deployment == "csr-opus" and outcome.agent_version is None
        assert outcome.prompt_version == hashlib.sha256(bodies[0]["system"].encode()).hexdigest()
        assert (outcome.tokens_in, outcome.tokens_out) == (150, 45)

    asyncio.run(verify())


@pytest.mark.parametrize(
    "failure",
    [
        "refusal",
        "max_tokens",
        "missing_text",
        "invalid_usage",
        "429",
        "redirect",
        "network",
        "auth",
    ],
)
def test_claude_provider_failures_route_to_review_without_external_effects(
    failure: str, alert: CanonicalItem, valid_result: TriageResult, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(_env_file=None, enable_escalation_model=False)
    requests = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        match failure:
            case "redirect":
                return httpx.Response(307, headers={"Location": "https://example.invalid/redirect"})
            case "429":
                return httpx.Response(429, text="synthetic-private-content")
            case "network":
                raise httpx.ConnectError("synthetic-private-content", request=request)
            case "missing_text":
                return message("", content=[{"type": "text", "text": ""}])
            case "invalid_usage":
                return message("{}", usage={"input_tokens": -1, "output_tokens": 0})
            case _:
                return message(valid_result.model_dump_json(), stop_reason=failure)

    async def verify() -> None:
        token = AsyncMock(return_value="fake-entra-token")
        if failure == "auth":
            token.side_effect = ClientAuthenticationError("synthetic-private-content")
        async with httpx.AsyncClient(
            base_url=BASE_URL, transport=httpx.MockTransport(reply)
        ) as client:
            outcome = await classify_item(
                alert, (), ClaudeClassifier(client, token, "csr-sonnet", None), settings
            )
        assert outcome.result is None and outcome.failure == "model_provider_error"
        assert outcome.attempts == 1 and len(requests) == (0 if failure == "auth" else 1)
        decision = decide(
            alert,
            RuleEngine.load(settings.rules_path).evaluate(alert),
            outcome.result,
            (),
            settings,
        )
        assert decision.policy_action is Action.REVIEW
        routing = route(decision, settings.run_mode, settings.run_mode)
        assert routing.servicenow_action is None and not routing.send_review_email

    asyncio.run(verify())
    assert "synthetic-private-content" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/anthropic",
        "https://fake.services.ai.azure.com.example.invalid/anthropic",
        "https://fake.services.ai.azure.com/api/projects/triage",
        "https://fake.services.ai.azure.com:444/anthropic",
        "http://fake.services.ai.azure.com/anthropic",
        "https://u:p@fake.services.ai.azure.com/anthropic",
        "https://fake.services.ai.azure.com/anthropic?redirect=true",
    ],
)
def test_claude_credentials_require_an_exact_foundry_account_endpoint(url: str) -> None:
    with pytest.raises(ValidationError, match="claude_base_url"):
        Settings(_env_file=None, llm_mode="claude", claude_base_url=url)


def test_worker_selects_claude_and_persists_a_shadow_decision(
    tmp_path: Path,
    alert: CanonicalItem,
    valid_result: TriageResult,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = AsyncMock()
    managed = Mock(return_value=credential)
    token_provider = Mock(return_value=AsyncMock(return_value="managed-identity-token"))
    client = httpx.AsyncClient
    requests = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return message(
            valid_result.model_dump_json(), usage={"input_tokens": 8, "output_tokens": 5}
        )

    def client_factory(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["follow_redirects"] is False
        return client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(claude, "ManagedIdentityCredential", managed)
    monkeypatch.setattr(claude, "get_bearer_token_provider", token_provider)
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    settings = Settings(
        _env_file=None,
        local_db=tmp_path / "claude.sqlite3",
        llm_mode="claude",
        claude_base_url=f"{BASE_URL}/",
        triage_model_deployment="csr-sonnet",
        enable_escalation_model=False,
        azure_client_id="synthetic-worker",
    )

    async def verify() -> None:
        async with open_inbox(settings) as inbox:
            await inbox.publish(alert)
        await run(settings, once=True)
        async with open_state(settings) as state:
            record = await state.get(alert.item_id, alert.received_utc.date().isoformat())
        assert record and record.model.output == valid_result
        assert record.model.deployment == "csr-sonnet"
        assert record.model.agent_version is None and record.model.prompt_version
        assert (record.model.tokens_in, record.model.tokens_out) == (8, 5)
        assert record.write_state == record.mail_state == "pending"
        assert record.servicenow_ticket is None

    asyncio.run(verify())
    managed.assert_called_once_with(client_id="synthetic-worker")
    token_provider.assert_called_once_with(credential, "https://ai.azure.com/.default")
    assert len(requests) == 1 and str(requests[0].url) == f"{BASE_URL}/v1/messages"
    credential.__aexit__.assert_awaited_once()


def test_claude_mode_requires_endpoint_and_disabled_escalation_is_not_called(
    alert: CanonicalItem,
) -> None:
    async def verify() -> None:
        with pytest.raises(ValueError, match="CLAUDE_BASE_URL"):
            async with open_claude_classifier(Settings(_env_file=None, llm_mode="claude")):
                pytest.fail("Opened an unconfigured Claude client")
        async with httpx.AsyncClient() as client:
            token = AsyncMock()
            classifier = ClaudeClassifier(client, token, "csr-sonnet", None)
            with pytest.raises(ModelCallError, match="escalation_not_configured"):
                await classifier.classify(build_request(alert, ()), ModelStage.ESCALATION)
            token.assert_not_awaited()

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("enabled", "failure", "expected"),
    [
        (False, None, ""),
        (True, None, ""),
        (True, ModelCallError("claude_request_failed"), "escalation.*claude_request_failed"),
        (True, TimeoutError(), "escalation.*timed out"),
        (True, ModelReply("{"), "escalation.*invalid triage JSON"),
        (True, "bad_ticket", "escalation.*unsupplied ticket"),
    ],
)
def test_claude_smoke_validates_each_configured_deployment(
    enabled: bool,
    failure: object,
    expected: str,
    alert: CanonicalItem,
    valid_result: TriageResult,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = ModelReply(valid_result.model_dump_json())
    if failure == "bad_ticket":
        result = valid_result.model_copy(update={"duplicate_of": "INC42"})
        failure = ModelReply(result.model_dump_json())
    classify = AsyncMock(side_effect=[valid, failure or valid])

    @asynccontextmanager
    async def open_mock(settings: Settings) -> Any:
        yield Mock(classify=classify)

    monkeypatch.setattr(claude, "open_claude_classifier", open_mock)
    settings = Settings(_env_file=None, enable_escalation_model=enabled)
    if expected:
        with pytest.raises(ValueError, match=expected):
            asyncio.run(check_claude_deployments(settings, alert))
    else:
        asyncio.run(check_claude_deployments(settings, alert))
    stages = [call.args[1] for call in classify.await_args_list]
    assert stages == [ModelStage.PRIMARY, ModelStage.ESCALATION][: 2 if enabled else 1]
