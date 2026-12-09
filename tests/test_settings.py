from pathlib import Path

import pytest
from pydantic import ValidationError

from triage.models import RunMode
from triage.settings import Settings, Thresholds


def test_defaults_and_template_agree() -> None:
    template = Path(__file__).resolve().parents[1] / "config/app_settings.template.env"
    defaults = Settings(_env_file=None)
    configured = Settings(_env_file=template)
    keys = {
        line.split("=", 1)[0].lower()
        for line in template.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    }
    assert keys == Settings.model_fields.keys()
    assert configured == defaults
    assert defaults.run_mode == RunMode.SHADOW
    assert defaults.grouping_window_seconds == 90
    assert not defaults.enable_vector_dedup
    assert defaults.llm_mode == "fake"


def test_settings_are_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_MODE", "assisted")
    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.91")
    monkeypatch.setenv("DUPLICATE_CONFIDENCE_THRESHOLD", "0.80")
    settings = Settings(_env_file=None)
    assert settings.run_mode == RunMode.ASSISTED
    assert settings.create == 0.91
    assert settings.duplicate == 0.80
    assert Thresholds(create_confidence_threshold=0.90).create == 0.90
    assert Thresholds().duplicate == 0.85
    assert Thresholds(confidence_threshold=0.99).suppress == 0.99


@pytest.mark.parametrize(
    ("key", "value"),
    [("GROUPING_WINDOW_SECONDS", "301"), ("CONFIDENCE_THRESHOLD", "nan"), ("RUN_MODE", "debug")],
)
def test_invalid_runtime_config_fails_at_startup(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
