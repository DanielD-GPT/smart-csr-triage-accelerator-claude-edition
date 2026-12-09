from pathlib import Path

from jobs.evaluation import Criteria, Metric, Observation, failures, measure
from triage.models import Action

ROOT = Path(__file__).resolve().parents[1]


def test_missing_evidence_and_unmatched_duplicates_cannot_pass() -> None:
    rows = [
        Observation(
            expected=Action.WORK_NOTE,
            predicted=Action.WORK_NOTE,
            expected_ticket="INC001",
            predicted_ticket="INC002",
            latency_segment="alert",
            seconds=3,
        ),
        Observation(
            expected=Action.CREATE,
            predicted=Action.SUPPRESS,
            expected_p1=True,
            predicted_p1=False,
            latency_segment="p1",
            seconds=60,
        ),
    ]
    metrics = measure(rows)
    assert metrics["duplicate_precision"] == Metric(value=0.0, count=1)
    assert metrics["duplicate_recall"] == Metric(value=0.0, count=1)
    assert metrics["suppression_precision"] == Metric(value=0.0, count=1)
    errors = failures(metrics, Criteria.load(ROOT / "config/success_criteria.yaml"))
    assert any("p95_p1: 60" in error for error in errors)
    assert "p95_csr: insufficient evidence" in errors
    assert "category_accuracy: insufficient evidence" in errors
