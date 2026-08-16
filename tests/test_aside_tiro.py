"""Tests for the Aside (browser digest) and Tiro (conversation) connectors."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from onlime.connectors import aside, tiro
from onlime.models import ContentType, SourceType


# --------------------------------------------------------------------------- #
# Aside
# --------------------------------------------------------------------------- #

def _make_history(path, rows, terms):
    """Build a minimal Chromium-style History db for testing."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT,
                           visit_count INTEGER, last_visit_time INTEGER);
        CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER,
                             visit_time INTEGER, visit_duration INTEGER);
        CREATE TABLE keyword_search_terms (keyword_id INTEGER, url_id INTEGER,
                             term TEXT, normalized_term TEXT);
        """
    )
    for i, (url, title, count, ts, dur) in enumerate(rows, start=1):
        conn.execute("INSERT INTO urls VALUES (?,?,?,?,?)", (i, url, title, count, ts))
        conn.execute("INSERT INTO visits VALUES (?,?,?,?)", (i, i, ts, dur))
    for j, (url_id, term) in enumerate(terms, start=1):
        conn.execute(
            "INSERT INTO keyword_search_terms VALUES (?,?,?,?)",
            (j, url_id, term, term.lower()),
        )
    conn.commit()
    conn.close()


def test_aside_query_filters_and_collapses(tmp_path):
    tz = ZoneInfo("Asia/Seoul")
    day = datetime(2026, 6, 25, 9, 0, tzinfo=tz)
    base = aside._chrome_time(day)

    rows = [
        ("https://github.com/a/b", "Repo B", 1, base + 5_000_000, 30_000_000),
        ("https://github.com/c/d", "Repo D", 1, base + 4_000_000, 20_000_000),
        ("https://github.com/e/f", "Repo F", 1, base + 3_000_000, 10_000_000),  # 3rd → dropped
        ("https://site.com/login?returnTo=x", "Login", 1, base + 2_000_000, 99_000_000),  # noise
        ("chrome://settings", "Settings", 1, base + 1_000_000, 99_000_000),  # skipped
        ("http://127.0.0.1:21420/x", "Local", 1, base + 1_500_000, 99_000_000),  # ignored host:port
        ("https://news.com/article", "Good Article", 1, base + 6_000_000, 5_000_000),
    ]
    terms = [(1, "python"), (7, "news")]
    db = tmp_path / "History"
    _make_history(db, rows, terms)

    visits, search = aside._query_digest(
        db, base, max_visits=40, ignore_hosts=["127.0.0.1", "newtab"], tz=tz
    )
    urls = {v["url"] for v in visits}

    assert "https://news.com/article" in urls
    assert "chrome://settings" not in urls            # scheme skip
    assert "https://site.com/login?returnTo=x" not in urls  # noise path
    assert "http://127.0.0.1:21420/x" not in urls     # host ignored despite port
    # github collapsed to at most 2 entries
    assert sum(1 for u in urls if "github.com" in u) == 2
    assert set(search) == {"python", "news"}


def test_aside_format_digest_empty():
    out = aside._format_digest([], [], "10:00")
    assert "웹 활동이 없습니다" in out
    assert "10:00" in out


def test_aside_replace_section_insert_then_replace():
    note = "## ==잡서\n\nfoo\n\n---\n#### 생성\n```\n```\n"
    once = aside._replace_section(note, "## 웹 활동", "BODY1")
    assert "## 웹 활동" in once
    assert "BODY1" in once
    # Inserted before the dataview footer, original content preserved.
    assert once.index("## 웹 활동") < once.index("#### 생성")
    assert "foo" in once

    twice = aside._replace_section(once, "## 웹 활동", "BODY2")
    assert "BODY2" in twice
    assert "BODY1" not in twice            # replaced, not duplicated
    assert twice.count("## 웹 활동") == 1   # idempotent


def test_aside_host_strips_port():
    assert aside._host("http://127.0.0.1:21420/billing") == "127.0.0.1"
    assert aside._host("https://Sub.Example.COM/x") == "sub.example.com"


# --------------------------------------------------------------------------- #
# Tiro
# --------------------------------------------------------------------------- #

def test_tiro_assemble_prefers_diarized():
    meta = {"guid": "g1", "title": "회의"}
    paragraphs = [
        {
            "diarizedSegments": [
                {"content": "안녕하세요.", "speaker": {"personName": "최동인"}},
                {"content": "네 반갑습니다.", "speaker": {"label": "SPEAKER_1"}},
            ],
            "summary": {"content": "- 인사"},
        },
        {
            "transcript": {"content": "다음 안건입니다."},
            "summary": {"content": "- 안건 시작"},
        },
    ]
    transcript, summary = tiro._assemble_note(meta, paragraphs)
    assert "[최동인] 안녕하세요." in transcript
    assert "[SPEAKER_1] 네 반갑습니다." in transcript
    assert "다음 안건입니다." in transcript      # fallback to plain transcript
    assert "- 인사" in summary and "- 안건 시작" in summary


def test_tiro_build_event_shape():
    meta = {
        "guid": "abc123",
        "title": "주간 회의",
        "createdAt": "2026-06-25T01:30:00Z",
        "participants": [{"name": "최동인"}, {"name": "김단영", "email": "x@y.z"}],
        "webUrl": "https://tiro.ooo/n/abc123",
        "recordingDurationSeconds": 3600,
    }
    event = tiro._build_event(meta, "전문 내용", "요약 내용")

    assert event["id"] == "tiro:abc123"
    assert event["source"] == SourceType.TIRO.value
    assert event["content_type"] == ContentType.CONVERSATION.value
    assert event["timestamp"] == "2026-06-25T10:30:00+09:00"   # UTC → KST
    # Title is metadata-only (not in body) so it can't leak into the filename.
    assert event["raw_content"].startswith("참석자: 최동인, 김단영")
    assert "주간 회의" not in event["raw_content"]
    assert "전문 내용" in event["raw_content"]
    assert "요약 내용" in event["raw_content"]
    assert event["metadata"]["title"] == "주간 회의"
    assert event["metadata"]["participants"] == ["최동인", "김단영"]
    assert event["metadata"]["transcript"] == "전문 내용"
    assert event["metadata"]["web_url"] == "https://tiro.ooo/n/abc123"
    assert event["metadata"]["duration_minutes"] == 60
    assert len(event["metadata"]["content_hash"]) == 12
    # The event must be reconstructible by the engine's parser.
    datetime.fromisoformat(event["timestamp"])


def test_tiro_assemble_empty_returns_blank():
    transcript, summary = tiro._assemble_note({"guid": "g"}, [])
    assert transcript == "" and summary == ""


def test_categorize_tiro_call_vs_meeting():
    """Tiro conversations route by title prefix: 통화 → Recording, else Meeting."""
    from datetime import datetime

    from onlime.models import RawEvent
    from onlime.processors.categorizer import categorize

    def ev(title):
        return RawEvent(
            id="tiro:x", source=SourceType.TIRO,
            content_type=ContentType.CONVERSATION, raw_content="...",
            timestamp=datetime.now(), metadata={"title": title},
        )

    assert categorize(ev("통화 박도현 도도개발자")) == "1.INPUT/Recording"
    assert categorize(ev("스타트업 투자 유치 전략 회의")) == "1.INPUT/Meeting"
    assert categorize(ev("")) == "1.INPUT/Meeting"  # untitled → meeting default


def test_tiro_kst_conversion():
    """Tiro createdAt (UTC) is converted to KST so daily-note buckets align."""
    assert tiro._to_kst_iso("2026-06-25T20:00:00Z") == "2026-06-26T05:00:00+09:00"
    assert tiro._to_kst_iso("2026-06-25T01:30:00+00:00").endswith("+09:00")
