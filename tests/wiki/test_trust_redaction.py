from __future__ import annotations

from onlime.wiki.redaction import (
    detect_sensitive,
    index_path,
    redact_index_document,
    redact_text,
)
from onlime.wiki.trust import SourceTrust, classify_source_trust


def test_tiro_meeting_and_recording_are_attributed() -> None:
    text = "---\nid: tiro:abc\nweb_url: https://platform.tiro.ooo/n/abc\n---\n# 기록\n"

    meeting = classify_source_trust("1.INPUT/Meeting/회의.md", text)
    recording = classify_source_trust("1.INPUT/Recording/통화.md", text)

    assert meeting.source_trust == SourceTrust.ATTRIBUTED_RECORD
    assert recording.source_trust == SourceTrust.ATTRIBUTED_RECORD


def test_non_tiro_recording_is_not_promoted() -> None:
    assessment = classify_source_trust("1.INPUT/Recording/메모.md", "# 개인 메모\n")
    assert assessment.source_trust == SourceTrust.RAW_UNCLASSIFIED


def test_ai_virtual_and_derived_distinctions() -> None:
    ai = classify_source_trust(
        "1.INPUT/Article/answer.md",
        "---\ngenerated_by: Claude\n---\n# 답변\n",
    )
    virtual = classify_source_trust(
        "1.INPUT/Article/case.md",
        "---\nsource: internal\n---\n# 가상 사례\n※ 가상 시나리오\n",
    )
    wiki = classify_source_trust("2.OUTPUT/Wiki/Concepts/X.md", "# X\n")
    derived = classify_source_trust("2.OUTPUT/Projects/X.md", "# X\n")

    assert ai.source_trust == SourceTrust.AI_GENERATED
    assert virtual.source_trust == SourceTrust.VIRTUAL
    assert wiki.source_trust == SourceTrust.WIKI_SYNTHESIS
    assert derived.source_trust == SourceTrust.DERIVED_OUTPUT


def test_redaction_covers_index_path_title_and_body() -> None:
    text = (
        "Bearer abcdefghijklmnop\n"
        "api_key=supersecretvalue\n"
        "eyJabcdefgh.abcdefgh.abcdefgh\n"
        "person@example.com 010-1234-5678 900101-1234567\n"
        "https://example.com/a?token=secret#frag"
    )
    document = redact_index_document(
        "1.INPUT/Recording/010-1234-5678 통화.md",
        "person@example.com",
        text,
    )

    combined = f"{document.path}\n{document.title}\n{document.content}"
    for secret in (
        "abcdefghijklmnop",
        "supersecretvalue",
        "eyJabcdefgh",
        "person@example.com",
        "010-1234-5678",
        "900101-1234567",
        "token=secret",
    ):
        assert secret not in combined
    assert document.path == index_path("1.INPUT/Recording/010-1234-5678 통화.md")
    assert "#".join(document.path.rsplit("#", 1)[:-1]).endswith("[REDACTED_PHONE] 통화.md")


def test_sensitive_detection_returns_counts_not_values() -> None:
    report = detect_sensitive("a@b.com 01012345678 9001011234567 password=hunter22")
    assert report["email"] == 1
    assert report["phone"] == 1
    assert report["rrn"] == 1
    assert report["secret_assignment"] == 1
    assert "hunter22" not in str(report)
    assert redact_text("a@b.com") == "[REDACTED_EMAIL]"
