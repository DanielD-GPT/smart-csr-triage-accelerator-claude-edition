from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from triage.models import CanonicalItem, Source
from triage.normalize import clean_key, normalize_signature, word_tokens


class RuleAction(StrEnum):
    FORCE_P1 = "force_p1"
    FORCE_REVIEW = "force_review"
    SUPPRESS = "suppress"


class RuleSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
    action: RuleAction
    sources: Annotated[tuple[Source, ...], Field(min_length=1)]
    phrases: Annotated[
        tuple[Annotated[str, StringConstraints(min_length=1, max_length=100)], ...],
        Field(min_length=1),
    ]

    @field_validator("phrases")
    @classmethod
    def require_words(cls, phrases: tuple[str, ...]) -> tuple[str, ...]:
        if any(not word_tokens(phrase) for phrase in phrases):
            raise ValueError("rule phrases must contain at least one word")
        return phrases

    @model_validator(mode="after")
    def safe_noise_scope(self) -> Self:
        if self.action is RuleAction.SUPPRESS and set(self.sources) != {Source.ALERT_MAILBOX}:
            raise ValueError("deterministic suppression must be scoped to alert_mailbox")
        return self


class RuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    rules: tuple[RuleSpec, ...]

    @model_validator(mode="after")
    def unique_ids(self) -> Self:
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError("rule IDs must be unique")
        return self


@dataclass(frozen=True, slots=True)
class RuleMatch:
    id: str
    action: RuleAction


@dataclass(frozen=True, slots=True)
class RuleEvaluation:
    version: str
    matches: tuple[RuleMatch, ...] = ()

    @property
    def matched(self) -> RuleMatch | None:
        return self.matches[0] if self.matches else None


class RuleEngine:
    @property
    def version(self) -> str:
        return self._version

    def __init__(self, config: RuleConfig) -> None:
        self._version = config.version
        precedence = {RuleAction.FORCE_P1: 0, RuleAction.FORCE_REVIEW: 1, RuleAction.SUPPRESS: 2}
        self._rules = tuple(
            (rule, tuple(f" {' '.join(word_tokens(phrase))} " for phrase in rule.phrases))
            for rule in sorted(config.rules, key=lambda rule: precedence[rule.action])
        )

    @classmethod
    def load(cls, path: Path) -> Self:
        with path.open(encoding="utf-8") as file:
            return cls(RuleConfig.model_validate(yaml.safe_load(file)))

    def evaluate(self, item: CanonicalItem) -> RuleEvaluation:
        text = tuple(
            f" {' '.join(word_tokens(value))} "
            for value in (item.subject, item.body_text, item.error_signature)
        )
        return RuleEvaluation(
            self._version,
            tuple(
                RuleMatch(rule.id, rule.action)
                for rule, phrases in self._rules
                if item.source in rule.sources
                and any(phrase in field for phrase in phrases for field in text)
            ),
        )


def has_critical_signal(item: CanonicalItem, rules: RuleEvaluation) -> bool:
    return item.priority_hint == 1 or any(
        hit.action is RuleAction.FORCE_P1 for hit in rules.matches
    )


def may_group(item: CanonicalItem, rules: RuleEvaluation, window_seconds: int) -> bool:
    return (
        window_seconds > 0
        and item.source is Source.ALERT_MAILBOX
        and not has_critical_signal(item, rules)
        and not any(hit.action is RuleAction.FORCE_REVIEW for hit in rules.matches)
        and bool(
            clean_key(item.oem_name)
            and clean_key(item.affected_job)
            and normalize_signature(item.error_signature)
        )
    )
