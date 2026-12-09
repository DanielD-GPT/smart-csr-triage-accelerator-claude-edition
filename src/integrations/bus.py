from time import time

from azure.servicebus import NEXT_AVAILABLE_SESSION, ServiceBusMessage, ServiceBusReceivedMessage
from azure.servicebus.aio import AutoLockRenewer, ServiceBusClient, ServiceBusReceiver
from azure.servicebus.exceptions import OperationTimeoutError

from integrations.sqlite_state import SQLiteState
from triage.models import CanonicalItem
from triage.worker import Delivery


class SQLiteInbox:
    def __init__(self, state: SQLiteState) -> None:
        self.state = state
        self.claimed: tuple[str, int] | None = None

    async def publish(self, item: CanonicalItem) -> None:
        await self.state.run(
            lambda db: (
                db.execute(
                    "INSERT OR IGNORE INTO inbox (id, session, body) VALUES (?,?,?)",
                    (str(item.item_id), item.session_id, item.model_dump_json().encode()),
                ).rowcount
            )
        )

    async def receive(self) -> Delivery | None:
        now = time()
        row = await self.state.run(
            lambda db: db.execute(
                """UPDATE inbox SET attempts=attempts+1, lease=? WHERE rowid=(
               SELECT rowid FROM inbox WHERE status='pending' AND lease<=?
               ORDER BY rowid LIMIT 1) RETURNING id, session, body, attempts""",
                (now + 180, now),
            ).fetchone()
        )
        if row is None:
            return None
        self.claimed = (row[0], row[3])
        return Delivery(row[2], row[0], row[1])

    async def settle(self, *, status: str) -> None:
        if self.claimed is None:
            raise RuntimeError("No current inbox claim")
        identity, attempts = self.claimed
        new_status = (
            "complete"
            if status == "complete"
            else "dead_letter"
            if status == "invalid" or attempts >= 5
            else "pending"
        )
        count = await self.state.run(
            lambda db: (
                db.execute(
                    "UPDATE inbox SET status=?,lease=0 "
                    "WHERE id=? AND attempts=? AND status='pending'",
                    (new_status, identity, attempts),
                ).rowcount
            )
        )
        self.claimed = None
        if count != 1:
            raise RuntimeError("Inbox settlement lost its lease")


class ServiceBusInbox:
    def __init__(self, client: ServiceBusClient, queue: str) -> None:
        self.client = client
        self.queue = queue
        self.receiver: ServiceBusReceiver | None = None
        self.renewer: AutoLockRenewer | None = None
        self.message: ServiceBusReceivedMessage | None = None

    async def publish(self, item: CanonicalItem) -> None:
        async with self.client.get_queue_sender(self.queue) as sender:
            await sender.send_messages(
                ServiceBusMessage(
                    item.model_dump_json(),
                    message_id=str(item.item_id),
                    session_id=item.session_id,
                    correlation_id=str(item.item_id),
                    content_type="application/json",
                )
            )

    async def receive(self) -> Delivery | None:
        self.renewer = AutoLockRenewer(max_lock_renewal_duration=180)
        self.receiver = self.client.get_queue_receiver(
            queue_name=self.queue,
            session_id=NEXT_AVAILABLE_SESSION,
            max_wait_time=5,
            auto_lock_renewer=self.renewer,
        )
        try:
            await self.receiver.__aenter__()
            messages = await self.receiver.receive_messages(max_message_count=1, max_wait_time=2)
        except OperationTimeoutError:
            messages = []
        except BaseException:
            await self.close()
            raise
        if not messages:
            await self.close()
            return None
        self.message = messages[0]
        # The publisher uses AMQP DATA. Other body kinds are malformed for this queue.
        parts = self.message.body
        try:
            body = b"".join(parts) if not isinstance(parts, bytes) else parts
        except TypeError:
            body = b""
        return Delivery(body, str(self.message.message_id), str(self.message.session_id))

    async def settle(self, *, status: str) -> None:
        if self.receiver is None or self.message is None:
            raise RuntimeError("No current Service Bus delivery")
        try:
            if status == "complete":
                await self.receiver.complete_message(self.message)
            elif status == "invalid":
                await self.receiver.dead_letter_message(self.message, reason="InvalidCanonicalItem")
            else:
                await self.receiver.abandon_message(self.message)
        finally:
            await self.close()

    async def close(self) -> None:
        try:
            if self.receiver is not None:
                await self.receiver.close()
        finally:
            if self.renewer is not None:
                await self.renewer.close()
            self.receiver = self.renewer = self.message = None
