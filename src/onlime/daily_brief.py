"""LLM-composed daily secretary brief (PRD §10).

Replaces the old system-telemetry pushes ("오늘 저장한 노트 N건") with a
brief composed from the live TaskFeed (action_lifecycle) + today's calendar:
what to do first, grouped by AI당 ontology layer, with overdue items up top,
delegated/waiting items separated, and chores folded away.

Morning brief is LLM-composed; the evening wrap-up is deterministic (cheap,
no hallucination risk) — completed/remaining counts + tomorrow's calendar.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog

from onlime.config import get_settings

logger = structlog.get_logger()

_LAYER_RE = re.compile(r"layer:(\S+)")
_SOON_DAYS = 7


def _layer_of(row: dict[str, Any]) -> str:
    """Extract the ontology layer stashed in notes (`layer:<X>`)."""
    m = _LAYER_RE.search(str(row.get("notes") or ""))
    return m.group(1) if m else "기타"


async def _today_events(tz: ZoneInfo, *, days: int = 1) -> list[dict[str, Any]]:
    """Today's (or next-N-days) calendar events, or [] if gcal unset/fails."""
    settings = get_settings()
    if not settings.gcal.enabled:
        return []
    token_path = Path(settings.gcal.token_file).expanduser()
    if not token_path.exists():
        return []
    try:
        from onlime.connectors.gcal import get_events
        start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        return await get_events(start, start + timedelta(days=days))
    except Exception:
        logger.warning("daily_brief.gcal_failed")
        return []


def _bucket_actions(open_rows: list[dict[str, Any]], today: date) -> dict[str, list[dict]]:
    """Split open actions into overdue / upcoming / delegated / backlog."""
    overdue, upcoming, delegated, backlog = [], [], [], []
    for r in open_rows:
        due_raw = (r.get("due_at") or "")[:10]
        due: date | None = None
        if due_raw:
            try:
                due = date.fromisoformat(due_raw)
            except ValueError:
                due = None
        if r.get("owner"):
            delegated.append(r)
        elif due and due <= today:
            overdue.append(r)
        elif due and due <= today + timedelta(days=_SOON_DAYS):
            upcoming.append(r)
        else:
            backlog.append(r)
    return {"overdue": overdue, "upcoming": upcoming, "delegated": delegated, "backlog": backlog}


def _fmt_action(r: dict[str, Any]) -> str:
    due = (r.get("due_at") or "")[:10]
    owner = r.get("owner")
    parts = [f"[{_layer_of(r)}]"]
    if owner:
        parts.append(f"@{owner}")
    if due:
        parts.append(f"D:{due}")
    parts.append(str(r.get("task_text", "")).strip())
    return " ".join(parts)


def _build_brief_prompt(
    today_str: str,
    events: list[dict[str, Any]],
    buckets: dict[str, list[dict]],
) -> str:
    ev_lines = []
    for ev in events:
        t = "종일" if ev.get("all_day") else (ev.get("start", "") or "")[11:16]
        line = f"- {t} {ev.get('summary', '')}".rstrip()
        if ev.get("location"):
            line += f" ({ev['location']})"
        ev_lines.append(line)

    # Backlog is large/low-signal → give the model layer counts + a few samples.
    from collections import Counter
    backlog = buckets["backlog"]
    layer_counts = Counter(_layer_of(r) for r in backlog)
    backlog_summary = ", ".join(f"{k} {v}건" for k, v in layer_counts.most_common())
    backlog_samples = "\n".join(_fmt_action(r) for r in backlog[:8])

    def block(rows: list[dict], cap: int = 40) -> str:
        return "\n".join(_fmt_action(r) for r in rows[:cap]) or "(없음)"

    return (
        "당신은 최동인의 chief-of-staff 비서입니다. 아래 데이터로 '오늘의 비서 브리핑'을 작성하세요.\n"
        "목표: 오늘 무엇을 먼저 해야 하는지 판단해서 알려주기. 단순 나열 금지.\n"
        "\n"
        "작성 규칙(엄격):\n"
        "- 이모지 금지. Markdown 금지(#, *, -, ** 등). 구분선·장식문자(━ ─ = · 등) 절대 금지. 순수 텔레그램 플레인 텍스트.\n"
        "- 섹션 제목은 짧은 한 줄(예: '지금 바로', 'AI당', '기다리는 중')로만.\n"
        "- 분량 엄수: 전체를 다 나열하지 말 것. 오늘·이번주 실제로 행동할 것에만 집중. 길어지면 안 됨.\n"
        "- 기한 지난 것을 맨 위 '지금 바로'에. 그 다음 행동 필요한 것만 온톨로지 레이어(AI당/참치상사/더해커톤/법률/영상콘텐츠/스타트업/AIPL/개인)별로.\n"
        "- 위임/대기 항목(@담당자)은 '기다리는 중'으로 묶되 핵심만(누구에게 무엇).\n"
        "- 무기한 백로그는 레이어별 건수만 마지막에 한 줄. 개별 나열 금지.\n"
        "- 항목마다 왜 중요한지 한 줄(짧게). 같은 정보 반복 금지.\n"
        "- 레이어 태그 [X]와 D:날짜는 판단에만 쓰고 출력엔 자연스럽게 녹이기.\n"
        "\n"
        f"오늘: {today_str}\n\n"
        f"[오늘 일정]\n{chr(10).join(ev_lines) if ev_lines else '(없음)'}\n\n"
        f"[기한 지났거나 오늘 마감 — 내 할일]\n{block(buckets['overdue'])}\n\n"
        f"[임박({_SOON_DAYS}일 내) — 내 할일]\n{block(buckets['upcoming'])}\n\n"
        f"[위임/대기 — 상대가 회신해야 함]\n{block(buckets['delegated'])}\n\n"
        f"[무기한 백로그] 총 {len(backlog)}건 (레이어별: {backlog_summary})\n"
        f"대표 항목:\n{backlog_samples}\n"
    )


async def build_morning_brief(
    store: Any,
    *,
    tz: ZoneInfo | None = None,
    today: date | None = None,
) -> str:
    """Compose the morning brief via LLM from TaskFeed + calendar."""
    settings = get_settings()
    tz = tz or ZoneInfo(settings.general.timezone)
    today = today or datetime.now(tz).date()
    today_str = today.strftime("%-m/%-d(%a)")

    events = await _today_events(tz)
    open_rows = await store.get_actions_by_state("open", limit=400) if store else []
    buckets = _bucket_actions(open_rows, today)

    # Nothing actionable → short honest line, skip the LLM.
    if not events and not any(buckets.values()):
        return f"{today_str} 오늘 잡힌 일정도, 추적 중인 할일도 없어. 깨끗한 하루네."

    prompt = _build_brief_prompt(today_str, events, buckets)
    try:
        from onlime.llm import call_llm
        text = await call_llm(prompt, max_tokens=1800, caller="morning_brief")
        return text.strip() or _fallback_brief(today_str, events, buckets)
    except Exception:
        logger.exception("daily_brief.llm_failed")
        return _fallback_brief(today_str, events, buckets)


def _fallback_brief(
    today_str: str, events: list[dict[str, Any]], buckets: dict[str, list[dict]]
) -> str:
    """Deterministic brief when the LLM is unavailable."""
    lines = [f"{today_str} 비서 브리핑", ""]
    if events:
        lines.append("오늘 일정")
        for ev in events:
            t = "종일" if ev.get("all_day") else (ev.get("start", "") or "")[11:16]
            lines.append(f"{t} {ev.get('summary','')}".rstrip())
        lines.append("")
    if buckets["overdue"]:
        lines.append(f"기한 지남/오늘 마감 ({len(buckets['overdue'])}건)")
        for r in buckets["overdue"][:15]:
            lines.append(_fmt_action(r))
        lines.append("")
    if buckets["upcoming"]:
        lines.append(f"임박 ({len(buckets['upcoming'])}건)")
        for r in buckets["upcoming"][:10]:
            lines.append(_fmt_action(r))
        lines.append("")
    if buckets["delegated"]:
        lines.append(f"기다리는 중 ({len(buckets['delegated'])}건)")
        for r in buckets["delegated"][:10]:
            lines.append(_fmt_action(r))
        lines.append("")
    if buckets["backlog"]:
        lines.append(f"무기한 백로그 {len(buckets['backlog'])}건")
    return "\n".join(lines).strip()


async def build_evening_summary(
    store: Any,
    *,
    tz: ZoneInfo | None = None,
    today: date | None = None,
) -> str:
    """Deterministic evening wrap-up — no system telemetry, no LLM."""
    settings = get_settings()
    tz = tz or ZoneInfo(settings.general.timezone)
    today = today or datetime.now(tz).date()
    today_iso = today.isoformat()
    today_str = today.strftime("%-m/%-d(%a)")

    completed = await store.get_actions_by_state("completed", limit=200) if store else []
    done_today = [r for r in completed if (r.get("completed_at") or "")[:10] == today_iso]

    open_rows = await store.get_actions_by_state("open", limit=400) if store else []
    buckets = _bucket_actions(open_rows, today)
    overdue_self = len(buckets["overdue"])

    events_tomorrow = await _today_events(tz, days=2)
    tomorrow = (today + timedelta(days=1)).isoformat()
    tmr = [e for e in events_tomorrow if (e.get("start", "") or "")[:10] == tomorrow]

    lines = [f"{today_str} 마무리", ""]
    lines.append(f"오늘 완료한 할일: {len(done_today)}건")
    if overdue_self:
        lines.append(f"아직 기한 지난 내 할일: {overdue_self}건 — 내일 1순위")
    if tmr:
        lines.append("")
        lines.append(f"내일 일정 {len(tmr)}건")
        for ev in tmr[:6]:
            t = "종일" if ev.get("all_day") else (ev.get("start", "") or "")[11:16]
            lines.append(f"{t} {ev.get('summary','')}".rstrip())
    return "\n".join(lines).strip()
