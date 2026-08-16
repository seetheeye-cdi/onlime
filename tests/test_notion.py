"""Tests for the Notion mirror (pure builders + vault note parsing)."""

from __future__ import annotations

from onlime.outputs import notion


def test_meeting_db_schema_has_core_properties():
    schema = notion.meeting_db_schema("회의록")
    props = schema["properties"]
    assert "제목" in props and "title" in props["제목"]
    assert props["날짜"] == {"date": {}}
    assert {o["name"] for o in props["유형"]["select"]["options"]} == {"통화", "회의"}
    assert "tiro_guid" in props and "Tiro" in props


def test_build_properties_call_vs_meeting():
    call = notion.build_meeting_properties(
        {"title": "2026-06-25 통화 박도현", "tiro_guid": "g1",
         "attendees": ["박도현"], "summary": "요약", "web_url": "https://t/n/g1",
         "duration_minutes": 5}
    )
    assert call["유형"]["select"]["name"] == "통화"
    assert call["날짜"]["date"]["start"] == "2026-06-25"
    assert call["제목"]["title"][0]["text"]["content"] == "2026-06-25 통화 박도현"
    assert call["참석자"]["multi_select"] == [{"name": "박도현"}]
    assert call["Tiro"]["url"] == "https://t/n/g1"
    assert call["길이(분)"]["number"] == 5
    assert call["tiro_guid"]["rich_text"][0]["text"]["content"] == "g1"

    meeting = notion.build_meeting_properties({"title": "2026-06-25 강지우 전략 회의"})
    assert meeting["유형"]["select"]["name"] == "회의"


def test_build_blocks_chunks_long_transcript():
    long_text = "\n".join(f"문장 {i} 입니다." for i in range(800))
    blocks = notion.build_meeting_blocks(
        {"summary": "요약", "action_items": ["일정 확정"],
         "tiro_summary": "- 논의", "transcript": long_text}
    )
    types = [b["type"] for b in blocks]
    assert "heading_2" in types and "to_do" in types and "paragraph" in types
    # every rich_text content stays under Notion's 2000-char cap
    for b in blocks:
        for rt in b.get(b["type"], {}).get("rich_text", []):
            assert len(rt["text"]["content"]) <= 2000
    assert len(blocks) <= 90  # respects per-request block cap


def test_parse_vault_note_roundtrip(tmp_path):
    note = tmp_path / "2026-06-25 통화 박도현.md"
    note.write_text(
        "---\n"
        "id: tiro:abc123\n"
        "title: 2026-06-25 통화 박도현\n"
        "created: '2026-06-25T17:00:00+09:00'\n"
        "people:\n- '[[박도현]]'\n"
        "attendees:\n- 박도현\n"
        "web_url: https://tiro.ooo/n/abc123\n"
        "duration_minutes: 5\n"
        "---\n\n"
        "# 2026-06-25 통화 박도현\n\n"
        "## 요약\n\n프로젝트 일정을 논의했다.\n\n"
        "## 액션 아이템\n\n- [ ] 일정 확정 (담당: 최동인)\n\n"
        "## Tiro 요약\n\n- 일정 논의\n\n"
        "## 대화 전문\n\n[A] 안녕하세요.\n[B] 네.\n",
        encoding="utf-8",
    )
    parsed = notion.parse_vault_note(note)
    assert parsed["tiro_guid"] == "abc123"
    assert parsed["title"] == "2026-06-25 통화 박도현"
    assert parsed["attendees"] == ["박도현"]
    assert parsed["web_url"] == "https://tiro.ooo/n/abc123"
    assert parsed["duration_minutes"] == 5
    assert "프로젝트 일정" in parsed["summary"]
    assert parsed["action_items"] == ["일정 확정 (담당: 최동인)"]
    assert "[A] 안녕하세요." in parsed["transcript"]


def test_parse_vault_note_skips_non_tiro(tmp_path):
    note = tmp_path / "old.md"
    note.write_text("---\nid: plaud:xyz\ntitle: 옛 회의\n---\n\n## 요약\n\nx\n", encoding="utf-8")
    assert notion.parse_vault_note(note)["tiro_guid"] == ""
