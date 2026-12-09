import argparse
import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from integrations.runtime import open_state
from jobs.console_metrics import VerifiedEvidence, assess_day
from jobs.evaluation import Criteria
from triage.settings import Settings


def gate(path: Path, criteria: Criteria, last_day: date) -> list[str]:
    issues: list[str] = []
    for offset in range(criteria.consecutive_days):
        day = last_day - timedelta(days=offset)
        report = path / f"{day}.json"
        try:
            evidence = VerifiedEvidence.model_validate_json(report.read_bytes())
        except (OSError, ValidationError):
            issues.append(f"{day}: verified daily report missing or invalid")
            continue
        issues.extend(f"{day}: {issue}" for issue in assess_day(evidence, criteria, day))
    return issues


async def publish(path: Path, criteria: Criteria, last_day: date) -> None:
    async with open_state(Settings()) as store:
        for offset in range(criteria.consecutive_days):
            day = last_day - timedelta(days=offset)
            report = path / f"{day}.json"
            if not report.is_file():
                continue
            evidence = VerifiedEvidence.model_validate_json(report.read_bytes())
            if evidence.validation_day != day:
                raise ValueError(f"{day}: validation-day mismatch")
            await store.save_doc(
                "metrics",
                {
                    "id": "verified",
                    "received_date": day.isoformat(),
                    **evidence.model_dump(mode="json"),
                },
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Report evidence readiness; never change run mode."
    )
    parser.add_argument("reports", type=Path)
    parser.add_argument("--criteria", type=Path, default=Path("config/success_criteria.yaml"))
    parser.add_argument(
        "--publish-metrics",
        action="store_true",
        help="Publish the supplied dated reports to the configured metrics store.",
    )
    parser.add_argument(
        "--last-day", type=date.fromisoformat, default=datetime.now(UTC).date() - timedelta(days=1)
    )
    args = parser.parse_args()
    criteria = Criteria.load(args.criteria)
    errors = gate(args.reports, criteria, args.last_day)
    if args.publish_metrics:
        asyncio.run(publish(args.reports, criteria, args.last_day))
    if errors:
        print("\n".join(errors))
        raise SystemExit(1)
    print(f"Evidence passed for {criteria.consecutive_days} days. Seek approval for assisted mode.")


if __name__ == "__main__":
    main()
