import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from azure.core import MatchConditions
from azure.core.credentials import AccessToken
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from azure.servicebus import NEXT_AVAILABLE_SESSION, ServiceBusMessage
from azure.servicebus.exceptions import OperationTimeoutError

from integrations import bus, servicenow
from integrations.cosmos_state import CosmosState, _decision_body
from integrations.graph_mail import GraphMailer, LocalMailer
from triage.catalog import Filters
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode
from triage.records import DecisionRecord, Group
from triage.router import EffectError
from triage.settings import Settings
from triage.storage import StateConflict


@pytest.fixture
def decision(alert: CanonicalItem) -> DecisionRecord:
    return DecisionRecord(
        item=alert,
        decision=PolicyDecision(
            policy_action=Action.REVIEW, requires_review=True, reason="fixture_review"
        ),
        run_mode=RunMode.SHADOW,
        rules_version="test",
        rule_matched=None,
    )


def test_servicenow_honors_retry_after_caps_delays_and_retries_only_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        responses = iter(
            [
                httpx.Response(429, headers={"Retry-After": "1000"}),
                httpx.Response(503),
                httpx.Response(200, json={"result": []}),
                httpx.Response(503),
                httpx.Response(429, headers={"Retry-After": "invalid"}),
                httpx.Response(500),
                httpx.Response(503),
                httpx.Response(400),
            ]
        )
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)
        async with httpx.AsyncClient(
            base_url="https://example.invalid",
            transport=httpx.MockTransport(lambda _: next(responses)),
        ) as http:
            client = servicenow.ServiceNowClient(http, Settings(_env_file=None))
            assert (await client.request("GET", "/api", retry=True)).json() == {"result": []}
            with pytest.raises(servicenow.ServiceNowError, match="HTTP 500"):
                await client.request("GET", "/api", retry=True)
            with pytest.raises(servicenow.ServiceNowError, match="HTTP 503"):
                await client.request("POST", "/api", retry=False)
            with pytest.raises(servicenow.ServiceNowError, match="HTTP 400"):
                await client.request("GET", "/api", retry=True)
        assert [args.args[0] for args in sleep.await_args_list] == [30, 0.5, 0.25, 0.5]

    asyncio.run(verify())


def test_servicenow_transport_retry_is_bounded_and_post_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        calls = []

        def disconnected(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            raise httpx.ReadTimeout("opaque client detail", request=request)

        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(disconnected), base_url="https://example.invalid"
        ) as http:
            client = servicenow.ServiceNowClient(http, Settings(_env_file=None))
            for method in ("GET", "POST"):
                with pytest.raises(
                    servicenow.ServiceNowError, match=r"^ServiceNow transport failure$"
                ):
                    await client.request(method, "/api", retry=method == "GET")
        assert calls == ["GET", "GET", "GET", "POST"]
        assert [args.args[0] for args in sleep.await_args_list] == [0.25, 0.5]

    asyncio.run(verify())


def test_oauth_refresh_reuses_token_and_rejects_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        clock = [100.0]
        monkeypatch.setattr(servicenow, "monotonic", lambda: clock[0])
        responses = iter(
            [
                {"access_token": "fixture-oauth", "expires_in": 120},
                {"access_token": "replacement", "expires_in": 60},
                {"access_token": ""},
            ]
        )
        paths = []

        def token(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            assert b"grant_type=client_credentials" in request.content
            return httpx.Response(200, json=next(responses))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(token), base_url="https://example.invalid"
        ) as http:
            client = servicenow.ServiceNowClient(
                http, Settings(_env_file=None, servicenow_client_id="fixture-id"), "fake-secret"
            )
            one, two = await asyncio.gather(client.headers(), client.headers())
            assert one == two == {"Authorization": "Bearer fixture-oauth"}
            clock[0] += 90
            assert (await client.headers())["Authorization"] == "Bearer replacement"
            clock[0] += 30
            with pytest.raises(servicenow.ServiceNowError, match="invalid shape"):
                await client.headers()
        assert paths == ["/oauth_token.do"] * 3

    asyncio.run(verify())


@pytest.mark.parametrize("status", [202, 429, 503, None])
def test_graph_notifications_require_accepted_response_and_do_not_replay(
    decision: DecisionRecord,
    status: int | None,
) -> None:
    async def verify() -> None:
        import json

        requests = []

        def graph(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if status is None:
                raise httpx.ReadTimeout("private response", request=request)
            return httpx.Response(status, content=b"hidden server details")

        identity = Mock(get_token=AsyncMock(return_value=AccessToken("mock-token", 100)))
        async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as http:
            mail = GraphMailer(
                http,
                identity,
                "svc@example.invalid",
                "review@example.invalid",
                "https://review.example.invalid/",
            )
            if status == 202:
                await mail.notify(decision)
            else:
                with pytest.raises(EffectError) as failure:
                    await mail.notify(decision)
                assert "hidden server details" not in str(failure.value)
                assert "private response" not in str(failure.value)
        assert len(requests) == 1
        request = requests[0]
        assert request.url.raw_path == b"/v1.0/users/svc%40example.invalid/sendMail"
        assert request.headers["Authorization"] == "Bearer mock-token"
        message = json.loads(request.content)["message"]
        assert str(decision.item.item_id) in message["body"]["content"]
        assert decision.item.body_text not in message["body"]["content"]
        assert message["toRecipients"] == [{"emailAddress": {"address": "review@example.invalid"}}]
        identity.get_token.assert_awaited_once_with("https://graph.microsoft.com/.default")

    asyncio.run(verify())


def test_local_mail_logs_only_decision_id(
    decision: DecisionRecord, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        asyncio.run(LocalMailer().notify(decision))
    assert caplog.records[-1].msg == "mock_review_mail"
    assert caplog.records[-1].__dict__["item_id"] == str(decision.item.item_id)
    assert decision.item.body_text not in caplog.text


async def docs(*items: dict[str, object]) -> AsyncIterator[dict[str, object]]:
    for item in items:
        yield item


def test_cosmos_revision_races_and_insert_replay_preserve_the_durable_record(
    decision: DecisionRecord,
) -> None:
    async def verify() -> None:
        server = _decision_body(decision) | {"_etag": "etag-1"}
        revised = decision.revised(mail_state="sent")
        container = Mock(
            read_item=AsyncMock(return_value=server),
            create_item=AsyncMock(side_effect=CosmosResourceExistsError),
            replace_item=AsyncMock(return_value=_decision_body(revised)),
        )
        state = CosmosState(Mock(get_container_client=Mock(return_value=container)))
        assert await state.insert(decision.revised(write_state="sent")) == decision
        assert (await state.update(revised)).mail_state == "sent"
        assert container.replace_item.await_args.kwargs == {
            "etag": "etag-1",
            "match_condition": MatchConditions.IfNotModified,
        }
        with pytest.raises(StateConflict, match="revision changed"):
            await state.update(decision.revised().revised())
        assert container.replace_item.await_count == 1
        container.replace_item.side_effect = CosmosAccessConditionFailedError
        with pytest.raises(StateConflict, match="Decision changed"):
            await state.update(revised)
        container.read_item.side_effect = CosmosResourceNotFoundError
        with pytest.raises(StateConflict, match="could not be read"):
            await state.insert(decision)
        assert await state.get(decision.item.item_id, decision.received_date) is None

    asyncio.run(verify())


def test_cosmos_group_conflict_does_not_replace_another_group_leader(
    decision: DecisionRecord,
) -> None:
    async def verify() -> None:
        item = decision.item
        group = Group(
            fingerprint=item.fingerprint,
            leader=item.item_id,
            received_date=decision.received_date,
            opened_at=item.received_utc,
            expires_at=item.received_utc + timedelta(seconds=90),
            ttl=120,
        )
        stored = {
            "leader": str(item.item_id),
            "_etag": "group-1",
            "payload": group.model_dump_json(),
        }
        container = Mock(
            read_item=AsyncMock(return_value=stored),
            create_item=AsyncMock(),
            replace_item=AsyncMock(),
        )
        state = CosmosState(Mock(get_container_client=Mock(return_value=container)))
        await state.open_group(group, None)
        assert container.create_item.await_args.args[0]["ttl"] == 120
        assert await state.group(item.fingerprint) == group
        await state.open_group(group, group)
        assert container.replace_item.await_args.kwargs["etag"] == "group-1"
        container.read_item.return_value = stored | {"leader": "different"}
        with pytest.raises(StateConflict, match="Group changed"):
            await state.open_group(group, group)
        assert container.replace_item.await_count == 1
        container.create_item.side_effect = CosmosResourceExistsError
        with pytest.raises(StateConflict, match="Group changed"):
            await state.open_group(group, None)

    asyncio.run(verify())


def test_cosmos_filters_parameterize_values_and_continue_with_stable_keys(
    decision: DecisionRecord,
) -> None:
    async def verify() -> None:
        body = _decision_body(decision)
        cursor = decision.item.received_utc.isoformat()
        first = body | {"cursor": cursor}
        container = Mock(
            query_items=Mock(side_effect=[docs(first, first), docs(first)]),
            upsert_item=AsyncMock(),
            create_item=AsyncMock(),
        )
        state = CosmosState(Mock(get_container_client=Mock(return_value=container)))
        filters = Filters(
            q="fixture",
            ticket="INC001",
            reconciled=True,
            outcome="mismatch",
            mode=RunMode.SHADOW,
            start=decision.item.received_utc.date(),
        )
        page = await state.page(filters, 1)
        query = container.query_items.call_args.args[0]
        params = container.query_items.call_args.kwargs["parameters"]
        assert "CONTAINS" in query and "ARRAY_CONTAINS" in query and "fixture" not in query
        assert any(p["value"] == "fixture" for p in params)
        assert page.items == [decision] and page.continuation is not None
        assert (await state.page(filters, 1, page.continuation)).continuation is None
        assert "c.id < @id" in container.query_items.call_args.args[0]
        with pytest.raises(ValueError, match="Invalid continuation"):
            await state.page(Filters(action=Action.CREATE), 1, page.continuation)
        await state.save_reconciliation(decision.received_date, {"matched": 1})
        assert container.upsert_item.await_args.args[0]["human_verified"] is False
        await state.save_doc(
            "audit", {"id": "test", "received_date": decision.received_date}, once=True
        )
        container.create_item.side_effect = CosmosResourceExistsError
        with pytest.raises(StateConflict, match="already been recorded"):
            await state.save_doc("audit", {"id": "test"}, once=True)

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("status", "operation"),
    [
        ("complete", "complete_message"),
        ("invalid", "dead_letter_message"),
        ("retry", "abandon_message"),
    ],
)
def test_service_bus_settles_receipts_and_releases_the_session(
    monkeypatch: pytest.MonkeyPatch,
    alert: CanonicalItem,
    status: str,
    operation: str,
) -> None:
    async def verify() -> None:
        message = Mock(
            body=[b'{"sample":', b"1}"], message_id=str(alert.item_id), session_id=alert.session_id
        )
        receiver = AsyncMock()
        receiver.receive_messages.return_value = [message]
        renewer = Mock(close=AsyncMock())
        monkeypatch.setattr(bus, "AutoLockRenewer", Mock(return_value=renewer))
        sender = AsyncMock()
        sender.__aenter__.return_value = sender
        azure = Mock(
            get_queue_receiver=Mock(return_value=receiver),
            get_queue_sender=Mock(return_value=sender),
        )
        inbox = bus.ServiceBusInbox(azure, "triage-items")
        await inbox.publish(alert)
        envelope: ServiceBusMessage = sender.send_messages.await_args.args[0]
        assert envelope.message_id == envelope.correlation_id == str(alert.item_id)
        assert envelope.session_id == alert.session_id
        delivery = await inbox.receive()
        assert (
            delivery
            and delivery.body == b'{"sample":1}'
            and delivery.identity == str(alert.item_id)
        )
        assert azure.get_queue_receiver.call_args.kwargs["session_id"] == NEXT_AVAILABLE_SESSION
        await inbox.settle(status=status)
        assert getattr(receiver, operation).await_args.args == (message,)
        receiver.close.assert_awaited_once()
        renewer.close.assert_awaited_once()
        with pytest.raises(RuntimeError, match="No current"):
            await inbox.settle(status=status)

    asyncio.run(verify())


def test_service_bus_empty_and_failed_receive_both_release_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify() -> None:
        receiver = AsyncMock()
        renewer = Mock(close=AsyncMock())
        monkeypatch.setattr(bus, "AutoLockRenewer", Mock(return_value=renewer))
        inbox = bus.ServiceBusInbox(Mock(get_queue_receiver=Mock(return_value=receiver)), "triage")
        receiver.receive_messages.side_effect = [
            OperationTimeoutError(),
            asyncio.CancelledError(),
            [Mock(body=["not bytes"])],
        ]
        assert await inbox.receive() is None
        with pytest.raises(asyncio.CancelledError):
            await inbox.receive()
        assert receiver.close.await_count == renewer.close.await_count == 2
        delivery = await inbox.receive()
        assert delivery is not None and delivery.body == b""
        await inbox.close()
        assert receiver.close.await_count == renewer.close.await_count == 3

    asyncio.run(verify())
