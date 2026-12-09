import argparse
import asyncio
import json
from pathlib import Path

from integrations.runtime import open_state
from triage.settings import Settings


async def main() -> None:
    parser = argparse.ArgumentParser(description="Export correction metadata for manual promotion.")
    parser.add_argument("--out", type=Path, default=Path("reports/candidate-examples.jsonl"))
    args = parser.parse_args()
    examples = []
    async with open_state(Settings()) as store:
        async for record in store.records(limit=1000):
            review = record.review
            if review and review.verdict == "correct" and review.approved:
                # Export labels only. The reviewer must supply de-identified examples separately.
                examples.append(
                    {
                        "item_id": str(record.item.item_id),
                        "received_date": record.received_date,
                        "prior_action": review.prior_action,
                        "corrected_action": record.decision.policy_action,
                        "labels": {
                            k: v
                            for k, v in (record.proposed_servicenow_payload or {}).items()
                            if k
                            in {
                                "category",
                                "subcategory",
                                "urgency",
                                "impact",
                                "priority",
                                "assignment_group",
                            }
                        },
                        "suggestion": "Validate recurring patterns against held-out data.",
                    }
                )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as file:
        for example in examples:
            file.write(json.dumps(example) + "\n")
    print(f"Exported {len(examples)} correction candidates to {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
