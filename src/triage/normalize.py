import hashlib
import json
import re
import unicodedata
from html.parser import HTMLParser
from typing import ClassVar

from triage.models import Source

_VOLATILE = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:z|[+-]\d{2}:?\d{2})?)?(?!\d)"
    r"|\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b"
    r"|\b(?:inc|req|ritm|task|ctask|chg|prb|csr|ticket)[-# ]?\d+\b"
    r"|\b\d+(?:[.,]\d+)*\b"
)
_TOKENS = re.compile(r"[^\W_]+")
_FILLER = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "is",
        "of",
        "on",
        "the",
        "to",
        "was",
        "with",
    }
)
_MAX_SIGNATURE_TERMS = 24


class _VisibleText(HTMLParser):
    _HIDDEN: ClassVar[frozenset[str]] = frozenset({"head", "script", "style", "template"})
    _BLOCK: ClassVar[frozenset[str]] = frozenset(
        {"br", "div", "p", "li", "tr", "td", "th", "h1", "h2", "h3", "section", "blockquote"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self.hidden.append(tag)
        if not self.hidden and tag in self._BLOCK:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.hidden:
            while self.hidden.pop() != tag:
                pass
        if not self.hidden and tag in self._BLOCK:
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def html_to_text(value: str) -> str:
    """Call only for payloads declared as HTML; keep actual plain text intact."""
    parser = _VisibleText()
    parser.feed(value)
    parser.close()
    return " ".join("".join(parser.parts).split())


def clean_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def word_tokens(value: str) -> tuple[str, ...]:
    return tuple(_TOKENS.findall(clean_key(value)))


def normalize_signature(value: str) -> str:
    cleaned = _VOLATILE.sub(" ", clean_key(value))
    significant = dict.fromkeys(term for term in word_tokens(cleaned) if term not in _FILLER)
    return " ".join(tuple(significant)[:_MAX_SIGNATURE_TERMS])[:512].rstrip()


def fingerprint(*, oem_name: str, affected_job: str, error_signature: str, source: Source) -> str:
    fields = [
        clean_key(oem_name),
        clean_key(affected_job),
        normalize_signature(error_signature),
        source,
    ]
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()
