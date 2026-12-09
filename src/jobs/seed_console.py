import asyncio
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from integrations.runtime import open_state
from jobs.console_metrics import aggregate_day
from triage.models import Action, CanonicalItem, PolicyDecision, RunMode, Source
from triage.records import DecisionRecord, ModelAudit
from triage.settings import Settings


async def main() -> None:
    settings = Settings()
    if settings.backend != "local" or settings.run_mode is not RunMode.SHADOW:
        raise SystemExit("Synthetic console seeding requires a local shadow stack")
    today = datetime.now(UTC).date()
    fingerprint = "a" * 64
    async with open_state(settings) as store:
        for offset in range(1, 8):
            day = today - timedelta(days=offset)
            leader = uuid5(NAMESPACE_URL, f"synthetic-console/{day}/0")
            for index, action in enumerate(Action):
                identity = uuid5(NAMESPACE_URL, f"synthetic-console/{day}/{index}")
                stamp = datetime.combine(day, time(10, index), tzinfo=UTC)
                item = CanonicalItem(
                    item_id=identity,
                    source=Source.CSR if index == 1 else Source.ALERT_MAILBOX,
                    received_utc=stamp,
                    subject=f"Synthetic {action} example",
                    body_text="Demonstration alert without real customer content.",
                    sender="",
                    oem_name="demo-oem",
                    affected_job="demo-job",
                    error_signature="demo",
                    raw_ref=f"raw/alert/{identity}.json",
                    csr_id=None,
                    attachments_meta=(),
                    fingerprint=fingerprint,
                    session_id=fingerprint,
                    priority_hint=None,
                    schema_version="1.0",
                )
                await store.insert(
                    DecisionRecord(
                        item=item,
                        run_mode=RunMode.SHADOW,
                        rules_version="synthetic",
                        rule_matched=None,
                        group_id=leader if index in (0, 2) else None,
                        is_group_member=index == 2,
                        decision=PolicyDecision(
                            policy_action=action,
                            requires_review=index in (0, 3),
                            reason="synthetic_demo",
                            forced_priority=1 if index == 0 else None,
                        ),
                        model=ModelAudit(tokens_in=80, tokens_out=15, deployment="synthetic"),
                        latency_ms=180 + index * 75,
                        stage_latency_ms={"rules_and_lookup": 10, "model": 85},
                        reconciliation=(
                            "matched"
                            if index == 0
                            else "possible_duplicate_requires_confirmation"
                            if index == 1
                            else "potential_false_suppression"
                            if index == 2 and offset == 1
                            else None
                        ),
                        actual_ticket="INC1001" if index == 0 else None,
                    )
                )
            await aggregate_day(store, day)


if __name__ == "__main__":
    asyncio.run(main())
