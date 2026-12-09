import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from triage.models import CanonicalItem, TriageResult

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["canonical_item", "triage_result"])
def test_json_schema_accepts_round_trip(
    name: str, alert: CanonicalItem, valid_result: TriageResult
) -> None:
    value = {"canonical_item": alert, "triage_result": valid_result}[name]
    schema = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(
        value.model_dump(mode="json")
    )
    assert type(value).model_validate_json(value.model_dump_json()) == value


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("unexpected", True),
        ("priority_hint", "1"),
        ("priority_hint", 0),
        ("received_utc", "2026-10-12T14:00:00"),
        ("item_id", "not-a-uuid"),
        ("raw_ref", "https://example.invalid/raw/blob?sig=placeholder"),
        ("raw_ref", "raw/../example.json"),
        ("raw_ref", "raw/%2E%2E/example.json"),
        ("source", "unregistered"),
        ("session_id", "b" * 64),
        ("schema_version", "2.0"),
        ("body_text", "x" * 16_385),
    ],
)
def test_rejects_bad_intake(alert: CanonicalItem, field: str, value: object) -> None:
    payload = alert.model_dump(mode="json") | {field: value}
    with pytest.raises(ValidationError):
        CanonicalItem.model_validate_json(json.dumps(payload))


def test_received_timestamp_is_normalized(alert: CanonicalItem) -> None:
    payload = alert.model_dump(mode="json") | {"received_utc": "2026-10-12T10:00:00-04:00"}
    result = CanonicalItem.model_validate_json(json.dumps(payload))
    assert result.received_utc == datetime(2026, 10, 12, 14, tzinfo=UTC)
    assert result.received_utc.tzinfo == UTC


def test_rejects_unknown_model_fields_and_bad_confidence(valid_result: TriageResult) -> None:
    payload = valid_result.model_dump(mode="json")
    for modified in [
        payload | {"duplicate_of": "x;bad"},
        payload | {"is_noise": 1},
        payload | {"schema_version": "1.0"},
        payload | {"confidence": {"overall": 2}},
    ]:
        with pytest.raises(ValidationError):
            TriageResult.model_validate_json(json.dumps(modified))


def test_nullable_fields_must_be_present(valid_result: TriageResult) -> None:
    payload = valid_result.model_dump(mode="json", exclude={"duplicate_of"})
    with pytest.raises(ValidationError, match="duplicate_of"):
        TriageResult.model_validate_json(json.dumps(payload))
