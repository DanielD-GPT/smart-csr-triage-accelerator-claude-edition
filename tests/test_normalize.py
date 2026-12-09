import string

import pytest

from triage.models import CanonicalItem, Source
from triage.normalize import clean_key, fingerprint, html_to_text, normalize_signature, word_tokens


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  LOAD \t Failed for the OEM   ", "load failed oem"),
        ("Batch failed INC0010231 CSR#103 RITM00132", "batch failed"),
        (
            "DB timeout 2026-03-01T22:32:42.842-0400 6bffd773-8481-4b9d-89ee-1423a8b7aa00 seq 591",
            "db timeout seq",
        ),
        ("system unavailable 22:15:34.120 2026-05-22 E403", "system unavailable e403"),
        ("\uff32\uff25\uff30\uff2f\uff32\uff34 failing failing now", "report failing now"),
        ("no timeout; not down", "no timeout not down"),
        ("08.00 523 12", ""),
        ("", ""),
    ],
)
def test_normalized_signature(raw: str, expected: str) -> None:
    signature = normalize_signature(raw)
    assert signature == expected
    assert normalize_signature(signature) == expected


def test_signature_is_bounded() -> None:
    all_terms = [f"token{char}" for char in string.ascii_lowercase]
    assert normalize_signature(" ".join(all_terms)).split() == all_terms[:24]
    assert len(normalize_signature("x" * 800)) == 512


def test_html_keeps_visible_text_only() -> None:
    html = (
        "<head><style>hide</style></head>"
        "<p>Batch <strong>failed</strong><br/> Load &amp; parse</p>"
        "<script>internal_should_not_appear()</script>"
        "<template><style>hide</style></template>"
        "<template/><div>Try again</div>"
    )
    assert html_to_text(html) == "Batch failed Load & parse Try again"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<template><head>hidden</template><p>visible", "visible"),
        ("<head><template>hidden</head><p>visible", "visible"),
        ("head<div>body</div>tail", "head body tail"),
        ("before<template/>after", "beforeafter"),
        ("a<p>l<em>o</em>ad</p>b&nbsp;&#x26; c", "a load b & c"),
        ("a<!-- comment -->b<br />c", "ab c"),
        ("a<template><p>b</p></template>c", "ac"),
        ("  Alpha <b></b> Beta\n\tGamma", "Alpha Beta Gamma"),
    ],
)
def test_html_whitespace_and_parser_recovery(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


def test_unicode_casefold_and_token_boundaries_are_canonical() -> None:
    assert clean_key("  \uff33tra\u00dfe \t\uff21  ") == "strasse a"
    assert word_tokens("a_b/c+d E403") == ("a", "b", "c", "d", "e403")
    assert normalize_signature(" E403 E403  REQ-123  B  E403") == "e403 b"
    assert normalize_signature("x" * 511 + " error") == "x" * 511


def test_fixture_fingerprint(alert: CanonicalItem) -> None:
    assert alert.fingerprint == fingerprint(
        oem_name=alert.oem_name,
        affected_job=alert.affected_job,
        error_signature=alert.error_signature,
        source=alert.source,
    )


def test_fingerprint_serializes_unicode_before_hashing() -> None:
    import hashlib

    canonical = b'["m\\u00fcnchen","job","timeout","csr"]'
    assert (
        fingerprint(
            oem_name="M\u00fcnchen",
            affected_job="Job",
            error_signature="timeout",
            source=Source.CSR,
        )
        == hashlib.sha256(canonical).hexdigest()
    )


def test_fingerprint_uses_all_four_normalized_fields() -> None:
    def key(oem: str, job: str, signature: str, source: Source = Source.ALERT_MAILBOX) -> str:
        return fingerprint(oem_name=oem, affected_job=job, error_signature=signature, source=source)

    baseline = key("Example OEM", "example job", "Load Failed")
    assert baseline == key(" example OEM ", "EXAMPLE\tJOB", "Load failed INC00323 at 10:21:30")
    assert (
        len(
            {
                baseline,
                key("different OEM", "example job", "Load Failed"),
                key("Example OEM", "test job", "Load Failed"),
                key("Example OEM", "example job", "Connect Failed"),
                key("Example OEM", "example job", "Load Failed", Source.CSR),
                key("Example", "OEM example job", "Load Failed"),
            }
        )
        == 6
    )
