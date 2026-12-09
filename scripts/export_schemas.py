import argparse
import json
from pathlib import Path

from pydantic import BaseModel

from triage.models import CanonicalItem, TriageResult

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Export or check the versioned intake contracts.")
    parser.add_argument(
        "--check", action="store_true", help="Fail if the schemas need regeneration."
    )
    args = parser.parse_args()
    targets: dict[str, type[BaseModel]] = {
        "canonical_item": CanonicalItem,
        "triage_result": TriageResult,
    }
    for name, model in targets.items():
        path = ROOT / "schemas" / f"{name}.schema.json"
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            **model.model_json_schema(mode="validation"),
        }
        rendered = json.dumps(schema, indent=2, sort_keys=True) + "\n"
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != rendered:
                parser.error(
                    f"{path.name} is stale; run uv run --no-sync python scripts/export_schemas.py"
                )
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_text(rendered, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
