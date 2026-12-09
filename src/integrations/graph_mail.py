import logging
from urllib.parse import quote

import httpx
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError

from triage.records import DecisionRecord
from triage.router import EffectError


class GraphMailer:
    def __init__(
        self,
        http: httpx.AsyncClient,
        identity: AsyncTokenCredential,
        sender: str,
        recipient: str,
        reviewer_url: str,
    ) -> None:
        self.http = http
        self.identity = identity
        self.sender = quote(sender, safe="")
        self.recipient = recipient
        self.reviewer_url = reviewer_url.rstrip("/")

    async def notify(self, record: DecisionRecord) -> None:
        url = f"{self.reviewer_url}/review/items/{record.item.item_id}"
        body = (
            f"Action: {record.decision.policy_action}\n"
            f"Reason: {record.decision.reason}\n"
            f"Candidate IDs: {', '.join(c.ticket for c in record.candidates)}\n"
            f"Review the proposed fields and complete evidence in the protected reviewer: {url}"
        )
        try:
            token = await self.identity.get_token("https://graph.microsoft.com/.default")
            result = await self.http.post(
                f"https://graph.microsoft.com/v1.0/users/{self.sender}/sendMail",
                headers={"Authorization": f"Bearer {token.token}"},
                json={
                    "message": {
                        "subject": "Smart CSR triage review requested",
                        "body": {"contentType": "Text", "content": body},
                        "toRecipients": [{"emailAddress": {"address": self.recipient}}],
                    },
                    "saveToSentItems": True,
                },
            )
        except (AzureError, httpx.RequestError):
            raise EffectError("Graph review submission not confirmed") from None
        if result.status_code != 202:
            raise EffectError(f"Graph sendMail returned HTTP {result.status_code}")


class LocalMailer:
    async def notify(self, record: DecisionRecord) -> None:
        logging.getLogger(__name__).info(
            "mock_review_mail", extra={"item_id": str(record.item.item_id)}
        )
