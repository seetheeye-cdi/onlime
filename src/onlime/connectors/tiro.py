"""Tiro meeting-notes app → conversation transcripts ingested into Onlime.

Polls the Tiro external REST API (https://api.tiro.ooo/v1/external) for recent
notes, assembles each note's diarized transcript + Tiro's own summary, and
emits a normal Onlime event so the engine runs its full pipeline (summarize,
action items, people CRM, vault note). Dedup is handled two ways: the engine
rejects duplicate event ids, and we skip the (token-heavy) paragraph fetch for
notes already in the state DB.

Auth: an API key created at https://platform.tiro.ooo/dashboard/api-keys,
stored in macOS Keychain (service=onlime, account=tiro-api-key) or the
TIRO_API_KEY env var. If no key is present the task skips gracefully.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog

from onlime.config import get_settings
from onlime.models import ContentType, SourceType
from onlime.security.log_sanitize import sanitize_exc
from onlime.security.secrets import get_secret_or_env

logger = structlog.get_logger()

_MAX_PARAGRAPH_PAGES = 50  # safety cap on pagination per note


def _participant_names(meta: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for p in meta.get("participants") or []:
        name = (p.get("name") or "").strip() if isinstance(p, dict) else str(p).strip()
        if name:
            names.append(name)
    return names


def _assemble_note(meta: dict[str, Any], paragraphs: list[dict]) -> tuple[str, str]:
    """Build (transcript_text, tiro_summary) from note paragraphs.

    Prefers diarized segments (speaker-tagged), falling back to plain
    transcript text. One sentence/segment per line per user convention.
    """
    transcript_lines: list[str] = []
    summary_parts: list[str] = []

    for para in paragraphs:
        segments = para.get("diarizedSegments") or []
        if segments:
            for seg in segments:
                content = (seg.get("content") or "").strip()
                if not content:
                    continue
                speaker = seg.get("speaker") or {}
                label = (speaker.get("personName") or speaker.get("label") or "").strip()
                if label:
                    transcript_lines.append(f"[{label}] {content}")
                else:
                    transcript_lines.append(content)
        else:
            text = ((para.get("transcript") or {}).get("content") or "").strip()
            if text:
                transcript_lines.append(text)

        summ = ((para.get("summary") or {}).get("content") or "").strip()
        if summ:
            summary_parts.append(summ)

    transcript = "\n".join(transcript_lines)
    summary = "\n".join(summary_parts)
    return transcript, summary


def _build_event(meta: dict[str, Any], transcript: str, summary: str) -> dict[str, Any]:
    guid = meta.get("guid") or meta.get("id")
    title = (meta.get("title") or "").strip() or "Tiro 대화"
    created = meta.get("createdAt") or datetime.now(timezone.utc).isoformat()
    # Normalize trailing Z to +00:00 for fromisoformat compatibility downstream.
    ts = created.replace("Z", "+00:00") if isinstance(created, str) else created

    names = _participant_names(meta)
    # First line becomes the note title (engine._make_title uses it), so keep it
    # a clean plain-text title — no leading "#" or it leaks into the filename.
    body_parts = [title]
    if names:
        body_parts.append(f"참석자: {', '.join(names)}")
    if summary:
        body_parts.append("\n## Tiro 요약\n" + summary)
    if transcript:
        body_parts.append("\n## 대화 전문\n" + transcript)
    raw_content = "\n".join(body_parts)

    return {
        "id": f"tiro:{guid}",
        "source": SourceType.TIRO.value,
        "content_type": ContentType.MESSAGE.value,
        "raw_content": raw_content,
        "timestamp": ts,
        "metadata": {
            "tiro_guid": guid,
            "title": title,
            "participants": names,
            "web_url": meta.get("webUrl"),
            "source_type": meta.get("sourceType"),
            "duration_seconds": meta.get("recordingDurationSeconds"),
            "tiro_summary": summary,
        },
    }


class TiroClient:
    """Thin async wrapper over the Tiro external REST API."""

    def __init__(self, api_base: str, api_key: str, timeout: float) -> None:
        self._base = api_base.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        self._timeout = timeout

    async def list_notes(self, created_from: datetime, size: int) -> list[dict]:
        params = {
            "createdAtFrom": created_from.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "size": size,
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base}/notes", headers=self._headers, params=params
            )
            resp.raise_for_status()
            return (resp.json() or {}).get("content", [])

    async def get_paragraphs(self, guid: str) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for _ in range(_MAX_PARAGRAPH_PAGES):
                params: dict[str, Any] = {"size": 200}
                if cursor:
                    params["cursor"] = cursor
                resp = await client.get(
                    f"{self._base}/notes/{guid}/paragraphs",
                    headers=self._headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json() or {}
                out.extend(data.get("content", []))
                cursor = data.get("nextCursor")
                if not cursor:
                    break
        return out


class TiroSyncTask:
    """Periodic poll of Tiro notes → engine queue (BackgroundTask wrapper)."""

    name = "tiro_sync"

    def __init__(
        self,
        interval_seconds: int = 1200,
        queue: asyncio.Queue[dict[str, Any]] | None = None,
    ) -> None:
        from onlime.maintenance.base import BackgroundTask

        outer = self
        self._queue = queue
        self._store = None

        class _Task(BackgroundTask):
            name = "tiro_sync"

            async def run_once(self_inner) -> None:
                outer._store = self_inner._store
                await outer._sync()

        self._bg = _Task(interval_seconds)

    def _api_key(self) -> str | None:
        settings = get_settings()
        try:
            return get_secret_or_env(settings.tiro.api_key_account, "TIRO_API_KEY")
        except RuntimeError:
            return None

    async def _already_processed(self, event_id: str) -> bool:
        if self._store is None:
            return False
        try:
            existing = await self._store.get_event(event_id)
        except Exception:
            return False
        return bool(existing and existing.get("status") not in (None, "failed"))

    async def _sync(self) -> None:
        settings = get_settings()
        if not settings.tiro.enabled:
            return

        api_key = self._api_key()
        if not api_key:
            logger.info(
                "tiro.skipped",
                reason="no API key (Keychain onlime/tiro-api-key or TIRO_API_KEY)",
            )
            return

        client = TiroClient(
            settings.tiro.api_base, api_key, settings.tiro.request_timeout_seconds
        )
        created_from = datetime.now(timezone.utc) - timedelta(
            days=settings.tiro.lookback_days
        )

        try:
            notes = await client.list_notes(created_from, settings.tiro.max_notes_per_cycle)
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "tiro.list_failed",
                status=exc.response.status_code,
                hint="API 키 또는 권한 확인 (platform.tiro.ooo)",
            )
            return
        except Exception as exc:
            logger.warning("tiro.list_error", error=sanitize_exc(exc))
            return

        emitted = 0
        for meta in notes:
            guid = meta.get("guid") or meta.get("id")
            if not guid:
                continue
            event_id = f"tiro:{guid}"
            if await self._already_processed(event_id):
                continue
            try:
                paragraphs = await client.get_paragraphs(guid)
            except Exception as exc:
                logger.warning("tiro.paragraphs_failed", guid=guid, error=sanitize_exc(exc))
                continue

            transcript, summary = _assemble_note(meta, paragraphs)
            if not transcript and not summary:
                continue
            event = _build_event(meta, transcript, summary)
            if self._queue is not None:
                await self._queue.put(event)
                emitted += 1

        if emitted:
            logger.info("tiro.sync", notes=len(notes), emitted=emitted)

    async def start(self, store=None) -> None:
        await self._bg.start(store)

    async def stop(self) -> None:
        await self._bg.stop()

    def status(self) -> dict[str, Any]:
        return self._bg.status()
