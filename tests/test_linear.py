"""Tests for the Linear issue builder."""

from __future__ import annotations

from onlime.outputs import linear


def test_build_issue_basic():
    title, desc = linear.build_issue(
        {"task": "텀시트 초안 보내기", "owner": "최동인", "due_date": "2026-07-01"},
        source_note="2026-06-25 통화 박도현",
    )
    assert title == "텀시트 초안 보내기"
    assert "**담당:** 최동인" in desc
    assert "**기한:** 2026-07-01" in desc
    assert "2026-06-25 통화 박도현" in desc
    assert "Onlime" in desc


def test_build_issue_minimal_and_truncation():
    long_task = "가" * 300
    title, desc = linear.build_issue({"task": long_task})
    assert len(title) == 255  # Linear title cap
    title2, _ = linear.build_issue({"title": "대체 키"})
    assert title2 == "대체 키"
    title3, _ = linear.build_issue({})
    assert title3 == "할 일"  # fallback
