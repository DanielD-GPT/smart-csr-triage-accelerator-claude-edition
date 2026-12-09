from pathlib import Path

import pytest

from triage.models import CanonicalItem, FieldConfidence, TriageResult

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def alert() -> CanonicalItem:
    return CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )


@pytest.fixture
def valid_result() -> TriageResult:
    return TriageResult(
        is_actionable=True,
        is_noise=False,
        is_p1_candidate=False,
        category="application",
        subcategory="batch",
        priority=3,
        urgency=2,
        impact=3,
        assignment_group="application_support",
        duplicate_of=None,
        duplicate_reason=None,
        confidence=FieldConfidence.model_validate(
            dict.fromkeys(FieldConfidence.model_fields, 0.99)
        ),
        proposed_short_description="Synthetic batch job failed",
        proposed_description="The example report did not load from the nightly batch.",
        work_note=None,
        rationale="The supplied text describes a failed batch process.",
        needs_human_review=False,
        review_reason=None,
    )
