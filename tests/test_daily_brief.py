"""Tests for the daily brief builder (pure logic; LLM/gcal not exercised)."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from onlime.daily_brief import (
    _bucket_actions,
    _fmt_action,
    _layer_of,
    build_evening_summary,
    _fallback_brief,
)

TODAY = date(2026, 6, 30)


def _row(task, *, owner=None, due=None, layer="기타", state="open", completed=None):
    return {
        "task_text": task, "owner": owner, "due_at": due,
        "notes": f"layer:{layer}", "state": state, "completed_at": completed,
    }


def test_layer_of_parses_notes():
    assert _layer_of({"notes": "layer:법률"}) == "법률"
    assert _layer_of({"notes": "no marker"}) == "기타"
    assert _layer_of({"notes": None}) == "기타"


def test_bucket_actions_splits_correctly():
    rows = [
        _row("기한초과", due="2026-06-25"),                 # overdue
        _row("오늘마감", due="2026-06-30"),                 # overdue (<= today)
        _row("임박", due="2026-07-03"),                     # upcoming (<=+7d)
        _row("먼미래", due="2026-09-01"),                   # backlog (>+7d)
        _row("위임", owner="강준서", due="2026-07-01"),      # delegated (owner wins)
        _row("무기한", owner=None, due=None),               # backlog
    ]
    b = _bucket_actions(rows, TODAY)
    assert [r["task_text"] for r in b["overdue"]] == ["기한초과", "오늘마감"]
    assert [r["task_text"] for r in b["upcoming"]] == ["임박"]
    assert [r["task_text"] for r in b["delegated"]] == ["위임"]
    assert {r["task_text"] for r in b["backlog"]} == {"먼미래", "무기한"}


def test_bucket_handles_malformed_due():
    rows = [_row("깨진날짜", due="내일"), _row("빈날짜", due="")]
    b = _bucket_actions(rows, TODAY)
    # both fall through to backlog (no valid due, no owner)
    assert len(b["backlog"]) == 2


def test_fmt_action_shape():
    s = _fmt_action(_row("정산하기", owner="강준서", due="2026-07-01", layer="더해커톤"))
    assert "[더해커톤]" in s and "@강준서" in s and "D:2026-07-01" in s and "정산하기" in s


def test_fallback_brief_no_markdown_no_emoji():
    rows = [_row("기한초과건", due="2026-06-20"), _row("위임건", owner="김박사")]
    b = _bucket_actions(rows, TODAY)
    text = _fallback_brief("6/30(화)", [], b)
    assert "기한초과건" in text
    assert "*" not in text and "#" not in text
    # plain text, no decorative box chars
    assert "━" not in text and "─" not in text


@pytest.mark.asyncio
async def test_evening_summary_counts(monkeypatch):
    store = MagicMock()

    async def _by_state(state, *, limit=100, owner=None):
        if state == "completed":
            return [
                _row("끝낸것", state="completed", completed="2026-06-30T10:00"),
                _row("어제끝", state="completed", completed="2026-06-29T10:00"),
            ]
        if state == "open":
            return [_row("기한초과", due="2026-06-20")]
        return []

    store.get_actions_by_state = AsyncMock(side_effect=_by_state)

    # avoid real gcal
    import onlime.daily_brief as db
    monkeypatch.setattr(db, "_today_events", AsyncMock(return_value=[]))

    text = await build_evening_summary(store, today=TODAY)
    assert "오늘 완료한 할일: 1건" in text       # only today's completion counts
    assert "기한 지난 내 할일: 1건" in text
