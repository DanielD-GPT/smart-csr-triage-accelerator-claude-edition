from pathlib import Path
from typing import Any

from triage.models import TriageResult

ROOT = Path(__file__).resolve().parents[2]
_LOCAL_VALIDATION_ONLY = {"maximum", "minimum", "maxLength", "minLength", "pattern", "title"}


def triage_instructions() -> str:
    return "\n\n".join(
        (ROOT / path).read_text(encoding="utf-8").strip()
        for path in ("prompts/triage_instructions.md", "data/examples/triage_examples.md")
    )


def _wire_schema(schema: dict[str, Any]) -> dict[str, Any]:
    # Pydantic still enforces constraints not supported by every inference endpoint.
    result = {key: value for key, value in schema.items() if key not in _LOCAL_VALIDATION_ONLY}
    for key in ("$defs", "properties"):
        if key in schema:
            result[key] = {name: _wire_schema(child) for name, child in schema[key].items()}
    if "anyOf" in schema:
        result["anyOf"] = [_wire_schema(child) for child in schema["anyOf"]]
    return result


def triage_schema() -> dict[str, Any]:
    return _wire_schema(TriageResult.model_json_schema())
