"""Aside AI browser → daily digest of pages viewed + search terms.

Reads Aside's Chromium-format ``History`` SQLite database (read-only, via a
temp copy because the browser holds a lock) and writes a curated digest of
what the user viewed and searched today into the daily note's ``## 웹 활동``
section. The section is replaced in-place each cycle (like GCal sync), so the
digest stays fresh without flooding the vault with 20k+ per-URL notes.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import structlog

from onlime.config import get_settings
from onlime.maintenance.base import BackgroundTask
from onlime.outputs.vault import atomic_write, render_daily_note

logger = structlog.get_logger()

# Chromium stores timestamps as microseconds since 1601-01-01 UTC.
_CHROME_EPOCH_OFFSET = 11_644_473_600  # seconds between 1601 and 1970

# URL schemes / prefixes that are never interesting in a "what did I read" digest.
_SKIP_PREFIXES = ("chrome://", "chrome-extension://", "about:", "aside://", "file://")

# Auth / redirect / callback noise — the user didn't "read" these.
_NOISE_PATH_RE = re.compile(
    r"(oauth|callback|/login|/signin|/sign-in|/auth/|/logout|"
    r"returnto=|/billing/return|/checkout/|/search\?q=)",
    re.IGNORECASE,
)

# Max entries to keep per host so one busy site can't dominate the digest.
_MAX_PER_HOST = 2
_TITLE_MAXLEN = 70


def _chrome_time(dt: datetime) -> int:
    """Convert a timezone-aware datetime to Chromium microsecond timestamp."""
    return int((dt.timestamp() + _CHROME_EPOCH_OFFSET) * 1_000_000)


def _local_hhmm(chrome_ts: int, tz: ZoneInfo) -> str:
    unix = chrome_ts / 1_000_000 - _CHROME_EPOCH_OFFSET
    return datetime.fromtimestamp(unix, tz).strftime("%H:%M")


def _clean_title(title: str, url: str) -> str:
    title = (title or "").strip()
    if not title:
        title = _host(url) or url
    # Markdown link text must not contain unescaped brackets.
    title = title.replace("[", "(").replace("]", ")").strip()
    if len(title) > _TITLE_MAXLEN:
        title = title[: _TITLE_MAXLEN - 1].rstrip() + "…"
    return title


def _host(url: str) -> str:
    """Lowercased hostname without port (urlparse.netloc keeps the port)."""
    return (urlparse(url).hostname or "").lower()


def _copy_history(src: Path) -> Path | None:
    """Copy the locked History db (+ WAL/SHM) to a temp file we can read."""
    if not src.exists():
        return None
    tmpdir = Path(tempfile.mkdtemp(prefix="onlime-aside-"))
    dst = tmpdir / "History"
    try:
        shutil.copy2(src, dst)
        for suffix in ("-wal", "-shm"):
            sidecar = src.with_name(src.name + suffix)
            if sidecar.exists():
                shutil.copy2(sidecar, dst.with_name(dst.name + suffix))
    except OSError as exc:
        logger.warning("aside.copy_failed", error=str(exc))
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None
    return dst


def _query_digest(
    db_path: Path,
    since_chrome: int,
    *,
    max_visits: int,
    ignore_hosts: list[str],
    tz: ZoneInfo,
) -> tuple[list[dict], list[str]]:
    """Return (visits, search_terms) for the window starting at since_chrome."""
    ignore = {h.lower() for h in ignore_hosts}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT u.url AS url, u.title AS title, u.visit_count AS visit_count,
                   v.visit_time AS visit_time, v.visit_duration AS duration
            FROM visits v JOIN urls u ON u.id = v.url
            WHERE v.visit_time >= ?
            ORDER BY v.visit_time DESC
            """,
            (since_chrome,),
        ).fetchall()

        # Dedup per URL, keeping latest visit + best dwell seen today.
        best: dict[str, dict] = {}
        for r in rows:
            url = r["url"] or ""
            if not url or url.startswith(_SKIP_PREFIXES):
                continue
            if _NOISE_PATH_RE.search(url):
                continue
            host = _host(url)
            if not host or any(host == ig or host.endswith("." + ig) for ig in ignore):
                continue
            dwell = (r["duration"] or 0) / 1_000_000
            cur = best.get(url)
            if cur is None:
                best[url] = {
                    "url": url,
                    "title": _clean_title(r["title"], url),
                    "host": host,
                    "visit_time": r["visit_time"],
                    "visit_count": r["visit_count"] or 1,
                    "dwell": dwell,
                }
            else:
                cur["dwell"] = max(cur["dwell"], dwell)
                cur["visit_time"] = max(cur["visit_time"], r["visit_time"])

        # Rank by dwell (engagement), then recency.
        candidates = sorted(
            best.values(),
            key=lambda v: (v["dwell"], v["visit_time"]),
            reverse=True,
        )
        # Collapse busy hosts: keep at most _MAX_PER_HOST entries each.
        per_host: dict[str, int] = {}
        capped: list[dict] = []
        for v in candidates:
            n = per_host.get(v["host"], 0)
            if n >= _MAX_PER_HOST:
                continue
            per_host[v["host"]] = n + 1
            capped.append(v)
            if len(capped) >= max_visits:
                break
        # Present most recent first.
        capped.sort(key=lambda v: v["visit_time"], reverse=True)
        for v in capped:
            v["hhmm"] = _local_hhmm(v["visit_time"], tz)

        terms_rows = conn.execute(
            """
            SELECT k.term AS term, MAX(u.last_visit_time) AS t
            FROM keyword_search_terms k JOIN urls u ON u.id = k.url_id
            WHERE u.last_visit_time >= ?
            GROUP BY k.normalized_term
            ORDER BY t DESC
            """,
            (since_chrome,),
        ).fetchall()
        terms = [r["term"].strip() for r in terms_rows if (r["term"] or "").strip()]

        return capped, terms
    finally:
        conn.close()


def _format_digest(visits: list[dict], terms: list[str], now_hhmm: str) -> str:
    lines: list[str] = []
    if terms:
        shown = " · ".join(f"`{t}`" for t in terms[:30])
        lines.append(f"**검색** ({len(terms)}건): {shown}")
        lines.append("")
    if visits:
        lines.append(f"**열람** ({len(visits)}건)")
        for v in visits:
            lines.append(f"- [{v['hhmm']}] [{v['title']}]({v['url']})")
    if not lines:
        lines.append("> 오늘 기록된 웹 활동이 없습니다.")
    lines.append("")
    lines.append(f"> 🔄 {now_hhmm} 갱신 · Aside")
    return "\n".join(lines)


def _replace_section(content: str, header: str, body: str) -> str:
    """Replace the ``header`` section body, or insert a new section.

    New sections are inserted before the dataview footer (``#### 생성``) when
    present, otherwise appended at the end.
    """
    lines = content.split("\n")
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        if lines[i].strip() == header and not replaced:
            out.append(lines[i])
            out.append("")
            out.append(body)
            out.append("")
            i += 1
            while i < len(lines) and not lines[i].startswith("## ") and lines[i].strip() != "---":
                i += 1
            replaced = True
            continue
        out.append(lines[i])
        i += 1

    if replaced:
        return "\n".join(out)

    section = ["", header, "", body, ""]
    for idx, line in enumerate(out):
        if line.startswith("#### 생성"):
            out[idx:idx] = section + ["---"]
            return "\n".join(out)
    return "\n".join(out + section)


class AsideDigestTask(BackgroundTask):
    """Refresh the daily note's web-activity digest from Aside history."""

    name = "aside_digest"

    async def run_once(self) -> None:
        import asyncio

        settings = get_settings()
        if not settings.aside.enabled:
            return

        src = Path(settings.aside.history_path).expanduser()
        if not src.exists():
            logger.info("aside.skipped", reason="History db not found", path=str(src))
            return

        tz = ZoneInfo(settings.general.timezone)
        now = datetime.now(tz)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        since_chrome = _chrome_time(today_start)

        # DB read + file copy are blocking → off the event loop.
        def _work() -> tuple[list[dict], list[str]]:
            db = _copy_history(src)
            if db is None:
                return ([], [])
            try:
                return _query_digest(
                    db,
                    since_chrome,
                    max_visits=settings.aside.max_visits,
                    ignore_hosts=settings.aside.ignore_hosts,
                    tz=tz,
                )
            finally:
                shutil.rmtree(db.parent, ignore_errors=True)

        visits, terms = await asyncio.to_thread(_work)

        body = _format_digest(visits, terms, now.strftime("%H:%M"))

        vault_root = settings.vault.root.expanduser()
        daily_dir = vault_root / settings.vault.daily_dir
        date_str = now.strftime("%Y-%m-%d")
        daily_path = daily_dir / f"{date_str}.md"

        if daily_path.exists():
            content = daily_path.read_text(encoding="utf-8")
        else:
            content = render_daily_note(date_str)

        updated = _replace_section(content, settings.aside.section_title, body)
        if updated != content:
            atomic_write(daily_path, updated)

        logger.info("aside.cycle", visits=len(visits), searches=len(terms), daily_note=date_str)
