"""Notion integration: mirror Tiro conversation notes into a Notion database.

Tiro is the single recording hub. Each Tiro conversation, once processed into
an Obsidian note (1.INPUT/Recording or 1.INPUT/Meeting), is also pushed to a
Notion "회의록" database so the same content accumulates in both places in the
same format.

Auth: a Notion internal integration token (notion.so/my-integrations), stored
in macOS Keychain (service=onlime, account=notion-api-key) or NOTION_TOKEN.
The integration must be shared with the target parent page/database.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import structlog
import yaml

from onlime.config import get_settings
from onlime.security.log_sanitize import sanitize_exc
from onlime.security.secrets import get_secret_or_env

logger = structlog.get_logger()

_API = "https://api.notion.com/v1"
_NOTION_VERSION = "2022-06-28"
_RICH_TEXT_LIMIT = 1900  # Notion caps a single rich_text content at 2000 chars
_MAX_BLOCKS_PER_CALL = 90  # Notion caps children at 100 per request; stay under


# --------------------------------------------------------------------------- #
# Pure builders (unit-testable, no network)
# --------------------------------------------------------------------------- #

def meeting_db_schema(title: str = "회의록") -> dict[str, Any]:
    """Property schema for the unified 회의록 database."""
    return {
        "title": [{"type": "text", "text": {"content": title}}],
        "properties": {
            "제목": {"title": {}},
            "날짜": {"date": {}},
            "유형": {"select": {"options": [
                {"name": "통화", "color": "blue"},
                {"name": "회의", "color": "green"},
            ]}},
            "참석자": {"multi_select": {}},
            "요약": {"rich_text": {}},
            "Tiro": {"url": {}},
            "tiro_guid": {"rich_text": {}},
            "길이(분)": {"number": {}},
        },
    }


def _rt(content: str) -> list[dict]:
    """Build a rich_text array, splitting on the 2000-char limit."""
    content = content or ""
    out: list[dict] = []
    for i in range(0, len(content) or 1, _RICH_TEXT_LIMIT):
        out.append({"type": "text", "text": {"content": content[i:i + _RICH_TEXT_LIMIT]}})
    return out or [{"type": "text", "text": {"content": ""}}]


def build_meeting_properties(note: dict[str, Any]) -> dict[str, Any]:
    """Map a parsed vault note → Notion page properties."""
    title = note.get("title") or "제목 없음"
    kind = "통화" if title.lstrip().split(" ", 1)[-1].startswith("통화") or "통화" in title[:14] else "회의"
    # Date prefix 'YYYY-MM-DD ...' or frontmatter created.
    m = re.match(r"(\d{4}-\d{2}-\d{2})", title)
    date = m.group(1) if m else (note.get("created") or "")[:10]

    props: dict[str, Any] = {
        "제목": {"title": [{"type": "text", "text": {"content": title[:200]}}]},
        "유형": {"select": {"name": kind}},
    }
    if date:
        props["날짜"] = {"date": {"start": date}}
    if note.get("attendees"):
        props["참석자"] = {"multi_select": [{"name": a[:100]} for a in note["attendees"][:25]]}
    if note.get("summary"):
        props["요약"] = {"rich_text": _rt(note["summary"][:1900])}
    if note.get("web_url"):
        props["Tiro"] = {"url": note["web_url"]}
    if note.get("tiro_guid"):
        props["tiro_guid"] = {"rich_text": _rt(note["tiro_guid"])}
    if note.get("duration_minutes") is not None:
        props["길이(분)"] = {"number": note["duration_minutes"]}
    return props


def _para(text: str) -> dict:
    return {"object": "block", "type": "paragraph",
            "paragraph": {"rich_text": _rt(text)}}


def _heading(text: str) -> dict:
    return {"object": "block", "type": "heading_2",
            "heading_2": {"rich_text": _rt(text)}}


def build_meeting_blocks(note: dict[str, Any]) -> list[dict]:
    """Build Notion page body blocks mirroring the vault note sections."""
    blocks: list[dict] = []
    if note.get("summary"):
        blocks.append(_heading("요약"))
        for chunk in _split_paragraphs(note["summary"]):
            blocks.append(_para(chunk))
    if note.get("action_items"):
        blocks.append(_heading("액션 아이템"))
        for item in note["action_items"]:
            blocks.append({"object": "block", "type": "to_do",
                           "to_do": {"rich_text": _rt(item), "checked": False}})
    if note.get("tiro_summary"):
        blocks.append(_heading("Tiro 요약"))
        for chunk in _split_paragraphs(note["tiro_summary"]):
            blocks.append(_para(chunk))
    if note.get("transcript"):
        blocks.append(_heading("대화 전문"))
        for chunk in _split_paragraphs(note["transcript"]):
            blocks.append(_para(chunk))
    return blocks[:_MAX_BLOCKS_PER_CALL]


def _split_paragraphs(text: str) -> list[str]:
    """Split text into <2000-char paragraph chunks, preserving line breaks."""
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > _RICH_TEXT_LIMIT:
            if cur:
                chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def parse_vault_note(path: Path) -> dict[str, Any]:
    """Parse a vault markdown note into the fields Notion needs."""
    text = path.read_text(encoding="utf-8", errors="ignore")
    fm: dict[str, Any] = {}
    body = text
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if m:
        try:
            fm = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            fm = {}
        body = m.group(2)

    def section(name: str) -> str:
        mm = re.search(rf"^## {re.escape(name)}\s*\n(.*?)(?=^## |\Z)", body, re.S | re.M)
        return mm.group(1).strip() if mm else ""

    action_lines = [
        re.sub(r"^- \[[ x]\]\s*", "", ln).strip()
        for ln in section("액션 아이템").split("\n")
        if ln.strip().startswith("- [")
    ]
    # people / attendees come as ['[[name]]'] in frontmatter
    def _unwiki(v):
        return [re.sub(r"^\[\[|\]\]$", "", str(x)).strip() for x in (v or [])]

    raw_id = str(fm.get("id", ""))
    return {
        # Only Tiro notes carry a tiro_guid; others stay "" and are skipped.
        "tiro_guid": raw_id[len("tiro:"):] if raw_id.startswith("tiro:") else "",
        "title": fm.get("title", path.stem),
        "created": str(fm.get("created", "")),
        "attendees": _unwiki(fm.get("attendees") or fm.get("people")),
        "web_url": fm.get("web_url", ""),
        "duration_minutes": fm.get("duration_minutes"),
        "summary": section("요약"),
        "tiro_summary": section("Tiro 요약"),
        "transcript": section("대화 전문"),
        "action_items": [a for a in action_lines if a],
    }


# --------------------------------------------------------------------------- #
# Notion REST client (async)
# --------------------------------------------------------------------------- #

class NotionClient:
    """Thin async wrapper over the Notion REST API."""

    def __init__(self, token: str, timeout: float = 30.0) -> None:
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": _NOTION_VERSION,
            "Content-Type": "application/json",
        }
        self._timeout = timeout

    async def _req(self, method: str, path: str, json: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.request(
                method, f"{_API}{path}", headers=self._headers, json=json
            )
            resp.raise_for_status()
            return resp.json()

    async def search(self, query: str = "", object_type: str | None = None) -> list[dict]:
        body: dict[str, Any] = {"query": query, "page_size": 100}
        if object_type:
            body["filter"] = {"value": object_type, "property": "object"}
        data = await self._req("POST", "/search", body)
        return data.get("results", [])

    async def create_database(self, parent_page_id: str, title: str = "회의록") -> dict:
        schema = meeting_db_schema(title)
        body = {"parent": {"type": "page_id", "page_id": parent_page_id}, **schema}
        return await self._req("POST", "/databases", body)

    async def query_database(self, db_id: str, start_cursor: str | None = None) -> dict:
        body: dict[str, Any] = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor
        return await self._req("POST", f"/databases/{db_id}/query", body)

    async def all_tiro_guids(self, db_id: str) -> set[str]:
        """Collect tiro_guid values already present in the DB (for dedup)."""
        guids: set[str] = set()
        cursor = None
        while True:
            data = await self.query_database(db_id, cursor)
            for page in data.get("results", []):
                prop = page.get("properties", {}).get("tiro_guid", {})
                for rt in prop.get("rich_text", []):
                    txt = rt.get("plain_text") or rt.get("text", {}).get("content")
                    if txt:
                        guids.add(txt)
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
        return guids

    async def create_meeting_page(self, db_id: str, note: dict[str, Any]) -> dict:
        body = {
            "parent": {"database_id": db_id},
            "properties": build_meeting_properties(note),
            "children": build_meeting_blocks(note),
        }
        return await self._req("POST", "/pages", body)

    async def get_block_children(self, block_id: str) -> list[dict]:
        out: list[dict] = []
        cursor = None
        while True:
            path = f"/blocks/{block_id}/children?page_size=100"
            if cursor:
                path += f"&start_cursor={cursor}"
            data = await self._req("GET", path)
            out.extend(data.get("results", []))
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
        return out

    async def archive_page(self, page_id: str) -> dict:
        """Send a page to Notion trash (recoverable for 30 days)."""
        return await self._req("PATCH", f"/pages/{page_id}", {"archived": True})


# --------------------------------------------------------------------------- #
# Background sync: vault Tiro notes → Notion 회의록 DB
# --------------------------------------------------------------------------- #

class NotionSyncTask:
    """Mirror new vault Tiro conversation notes into the Notion 회의록 DB."""

    name = "notion_sync"

    def __init__(self, interval_seconds: int = 1800) -> None:
        from onlime.maintenance.base import BackgroundTask

        outer = self

        class _Task(BackgroundTask):
            name = "notion_sync"

            async def run_once(self_inner) -> None:
                await outer._sync()

        self._bg = _Task(interval_seconds)
        self._synced: set[str] = set()
        self._guids_loaded = False

    def _token(self) -> str | None:
        settings = get_settings()
        try:
            return get_secret_or_env(settings.notion.api_key_account, "NOTION_TOKEN")
        except RuntimeError:
            return None

    async def _sync(self) -> None:
        settings = get_settings()
        if not settings.notion.enabled:
            return
        token = self._token()
        if not token:
            logger.info("notion.skipped", reason="no token (Keychain onlime/notion-api-key)")
            return
        db_id = settings.notion.database_id
        if not db_id:
            db_file = Path(settings.notion.database_id_file).expanduser()
            if db_file.exists():
                db_id = db_file.read_text(encoding="utf-8").strip()
        if not db_id:
            logger.info("notion.skipped", reason="no database_id (run notion setup first)")
            return

        client = NotionClient(token, settings.notion.request_timeout_seconds)

        # Load existing guids once (dedup against what's already in Notion).
        if not self._guids_loaded:
            try:
                self._synced = await client.all_tiro_guids(db_id)
                self._guids_loaded = True
                logger.info("notion.guids_loaded", count=len(self._synced))
            except Exception as exc:
                logger.warning("notion.guid_load_failed", error=sanitize_exc(exc))
                return

        vault = settings.vault.root.expanduser()
        dirs = [vault / "1.INPUT" / "Recording", vault / "1.INPUT" / "Meeting"]
        created = 0
        for d in dirs:
            if not d.exists():
                continue
            for f in sorted(d.glob("*.md")):
                try:
                    note = parse_vault_note(f)
                except Exception:
                    continue
                guid = note.get("tiro_guid")
                if not guid or guid in self._synced:
                    continue
                try:
                    await client.create_meeting_page(db_id, note)
                    self._synced.add(guid)
                    created += 1
                except Exception as exc:
                    logger.warning("notion.create_failed", note=f.name, error=sanitize_exc(exc))
        if created:
            logger.info("notion.sync", created=created, total=len(self._synced))

    async def start(self, store=None) -> None:
        await self._bg.start(store)

    async def stop(self) -> None:
        await self._bg.stop()

    def status(self) -> dict[str, Any]:
        return self._bg.status()
