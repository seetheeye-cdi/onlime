"""Background task: sync today's Google Calendar events to daily note."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import structlog

from onlime.config import get_settings
from onlime.maintenance.base import BackgroundTask
from onlime.outputs.vault import atomic_write

logger = structlog.get_logger()


def _replace_schedule_section(content: str, schedule_text: str) -> str:
    """Replace the '## 일정' section content in a daily note.

    Preserves everything before and after the section (including ---
    separators). Replaces the section body with schedule_text.
    """
    lines = content.split("\n")
    new_lines: list[str] = []
    i = 0
    replaced = False

    while i < len(lines):
        if lines[i].strip() in ("## 일정", "## 오늘의 일정") and not replaced:
            lines[i] = "## 일정"  # normalize old name
            new_lines.append(lines[i])
            new_lines.append("")
            new_lines.append(schedule_text)
            new_lines.append("")
            # Skip old section body until --- or ## or end
            i += 1
            while i < len(lines) and not lines[i].startswith("## ") and lines[i].strip() != "---":
                i += 1
            replaced = True
            continue
        new_lines.append(lines[i])
        i += 1

    if not replaced:
        # Section not found — append it
        new_lines.append("")
        new_lines.append("## 일정")
        new_lines.append("")
        new_lines.append(schedule_text)
        new_lines.append("")

    return "\n".join(new_lines)


class GCalSyncTask(BackgroundTask):
    """Sync today's GCal events to daily note every N minutes."""

    name = "gcal_sync"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._people_resolver = None
        self._auth_notified: bool = False

    def set_people_resolver(self, resolver) -> None:
        """Inject PeopleResolver for attendee name resolution."""
        self._people_resolver = resolver

    async def run_once(self) -> None:
        from pathlib import Path

        from onlime.connectors.gcal import format_events_text, get_events

        # Skip if GCal not set up yet
        settings = get_settings()
        token_path = Path(settings.gcal.token_file).expanduser()
        if not token_path.exists():
            logger.info("gcal_sync.skipped", reason="token.json not found")
            return

        settings = get_settings()
        vault_root = settings.vault.root.expanduser()
        daily_dir = vault_root / settings.vault.daily_dir

        # Fetch today's events (timezone-aware to avoid UTC offset issues)
        tz = ZoneInfo(settings.general.timezone)
        now = datetime.now(tz)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days_forward = getattr(settings.gcal, "sync_days_forward", 1)
        today_end = today_start + timedelta(days=days_forward)

        try:
            events = await get_events(today_start, today_end)
        except RuntimeError as e:
            logger.warning("gcal_sync.auth_failed", error=str(e))
            if not self._auth_notified:
                self._auth_notified = True
                logger.warning(
                    "gcal_sync.auth_failed_once",
                    hint="python scripts/setup_gcal.py 재실행 필요",
                )
            return

        # Resolve attendee emails → names via PeopleResolver
        if self._people_resolver and events:
            for ev in events:
                if ev.get("attendees"):
                    ev["attendees"] = [
                        self._people_resolver.resolve(e) or e.split("@")[0]
                        for e in ev["attendees"]
                    ]

        schedule_text = format_events_text(events)

        # Update daily note
        date_str = now.strftime("%Y-%m-%d")
        daily_path = daily_dir / f"{date_str}.md"

        if daily_path.exists():
            content = daily_path.read_text(encoding="utf-8")
        else:
            from onlime.outputs.vault import render_daily_note
            content = render_daily_note(date_str)

        updated = _replace_schedule_section(content, schedule_text)
        atomic_write(daily_path, updated)

        logger.info(
            "gcal_sync.cycle",
            events=len(events),
            daily_note=date_str,
        )
