import argparse
from datetime import UTC, datetime
from time import monotonic, sleep
from uuid import uuid4

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Exercise the local HTTP intake-to-review flow.")
    parser.add_argument("--intake", default="http://127.0.0.1:8001")
    parser.add_argument("--review", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    now = datetime.now(UTC)
    with httpx.Client(timeout=5, trust_env=False) as http:
        accepted = http.post(
            f"{args.intake}/intake",
            json={
                "source": "csr",
                "source_id": f"synthetic/{uuid4()}",
                "received_at": now.isoformat(),
                "subject": "Payment outage: synthetic workflow smoke",
                "body": "<p>Synthetic input only</p>",
                "is_html": True,
                "oem": "mock-oem",
                "job": "mock-job",
            },
        )
        accepted.raise_for_status()
        identity = accepted.json()["item_id"]
        end = monotonic() + 30
        while monotonic() < end:
            response = http.get(f"{args.review}/review/items/{identity}")
            if response.status_code == 404:
                sleep(0.5)
                continue
            response.raise_for_status()
            body = response.text
            if not all(
                token in body
                for token in (
                    "Would have: created incident",
                    "deterministic_p1",
                    "Synthetic input only",
                )
            ):
                raise SystemExit("Incorrect durable shadow decision")
            console = http.get(f"{args.review}/console/items/{identity}")
            console.raise_for_status()
            if (
                "Would have: created incident" not in console.text
                or "Synthetic input only" in console.text
            ):
                raise SystemExit("Incorrect console shadow decision or redaction")
            for path in ("/console", "/console/items", "/console/reconciliation", "/review"):
                http.get(f"{args.review}{path}").raise_for_status()
            print("Local intake, worker, Reviewer App and Operations Console smoke passed")
            return
        raise SystemExit("Worker did not persist the synthetic decision before the deadline")


if __name__ == "__main__":
    main()
