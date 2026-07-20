"""Main async pipeline orchestrator."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

import structlog

from onlime.config import get_settings
from onlime.models import ContentType, ProcessedEvent, RawEvent, SourceType
from onlime.outputs.vault import append_to_daily_note, write_note
from onlime.processors.categorizer import categorize, extract_hashtags
from onlime.processors.name_resolver import (
    VaultNameIndex,
    resolve_keywords,
    resolve_wikilinks,
)
from onlime.processors.people_resolver import PeopleResolver
from onlime.processors.people_crm import PeopleCRM
from onlime.processors.action_lifecycle import ActionLifecycle
from onlime.processors.action_items import extract_action_items
from onlime.processors.summarizer import generate_title, summarize
from onlime.state.store import StateStore

logger = structlog.get_logger()


def _dict_to_raw_event(data: dict[str, Any]) -> RawEvent:
    """Reconstruct a RawEvent from a queue dict."""
    return RawEvent(
        id=data["id"],
        source=SourceType(data["source"]),
        content_type=ContentType(data["content_type"]),
        raw_content=data["raw_content"],
        timestamp=datetime.fromisoformat(data["timestamp"]),
        metadata=data.get("metadata", {}),
    )


def _make_title(raw: RawEvent) -> str:
    """Generate a title from content."""
    text = raw.raw_content.strip()
    # For links (including reclassified VIDEO/ARTICLE), use the URL as title hint
    if raw.content_type in (ContentType.LINK, ContentType.VIDEO, ContentType.ARTICLE):
        url_match = re.search(r"https?://\S+", text)
        url = url_match.group(0) if url_match else ""
        non_url = re.sub(r"https?://\S+", "", text).strip()
        return non_url[:60] if non_url else url[:60]
    # General: first line or first 60 chars
    first_line = text.split("\n", 1)[0]
    return first_line[:60]


class _RoutingQueue:
    """Duck-typed asyncio.Queue that routes events to fast or heavy lane.

    Messages go to the fast lane, links to the web lane, and everything else
    to the heavy lane so web extraction is not blocked behind STT/backfills.
    """

    _FAST_TYPES = {"message"}
    _WEB_TYPES = {"link"}

    def __init__(self) -> None:
        self.fast: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.web: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.heavy: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def put(self, event: dict[str, Any]) -> None:
        ct = event.get("content_type", "")
        if ct in self._FAST_TYPES:
            await self.fast.put(event)
        elif ct in self._WEB_TYPES:
            await self.web.put(event)
        else:
            await self.heavy.put(event)

    def task_done(self) -> None:
        pass  # each sub-queue handles its own


class Engine:
    """Async event processing engine with worker pool."""

    def __init__(self, state: StateStore) -> None:
        self.state = state
        self.queue = _RoutingQueue()
        self._workers: list[asyncio.Task[None]] = []
        self._running = False
        self._telegram_app: Any = None  # for sending confirmations
        self._redirect_base_url: str | None = None  # http bridge for obsidian:// links
        self._name_index = VaultNameIndex()  # canonical wikilink resolver
        self._people_resolver = PeopleResolver(self._name_index)
        self._people_crm: PeopleCRM | None = None  # wired in Phase 3 from cli.py
        self._action_lifecycle: ActionLifecycle | None = None

    def set_people_crm(self, crm: PeopleCRM) -> None:
        self._people_crm = crm

    def set_action_lifecycle(self, lifecycle: ActionLifecycle) -> None:
        self._action_lifecycle = lifecycle

    def set_telegram_app(self, app: Any) -> None:
        """Store reference to Telegram app for sending confirmations."""
        self._telegram_app = app

    def set_redirect_base_url(self, base_url: str) -> None:
        """Store the base URL of the local HTTP→obsidian:// redirect bridge."""
        self._redirect_base_url = base_url.rstrip("/")

    async def start(self, num_heavy_workers: int = 3, num_web_workers: int = 2) -> None:
        self._running = True
        # Build vault name index for wikilink canonicalization
        settings = get_settings()
        await asyncio.to_thread(self._name_index.build, settings.vault.root)
        # Build people resolver (phone/email/alias → canonical name)
        await asyncio.to_thread(self._people_resolver.build, settings.vault.root)
        # 1 fast worker for messages, dedicated web workers for link extraction,
        # plus heavy workers for STT and other long-running jobs.
        fast_task = asyncio.create_task(self._worker("fast-worker", self.queue.fast))
        self._workers.append(fast_task)
        for i in range(num_web_workers):
            task = asyncio.create_task(self._worker(f"web-worker-{i}", self.queue.web))
            self._workers.append(task)
        for i in range(num_heavy_workers):
            task = asyncio.create_task(self._worker(f"worker-{i}", self.queue.heavy))
            self._workers.append(task)
        total = 1 + num_web_workers + num_heavy_workers
        logger.info(
            "engine.started",
            workers=total,
            fast=1,
            web=num_web_workers,
            heavy=num_heavy_workers,
            name_index=self._name_index.size,
        )

    async def stop(self) -> None:
        self._running = False
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("engine.stopped")

    async def submit(self, event: dict[str, Any]) -> None:
        await self.queue.put(event)

    async def _worker(self, name: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        logger.info("worker.started", worker=name)
        while self._running:
            try:
                event = await asyncio.wait_for(q.get(), timeout=5.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            try:
                await self._process(event)
                q.task_done()
            except Exception:
                logger.exception("worker.error", worker=name, event_id=event.get("id"))
                q.task_done()

    # ------------------------------------------------------------------
    # Content-type enrichment helpers
    # ------------------------------------------------------------------

    async def _enrich_photo(
        self, raw: RawEvent, extra_fm: dict[str, Any], event_id: str,
    ) -> tuple[str, str | None]:
        """EXIF extraction + Claude Vision for photos.

        Returns (full_text, template_name).
        """
        full_text = raw.raw_content
        template_name: str | None = None

        image_path = raw.metadata.get("file_path")
        if not image_path:
            return full_text, template_name

        try:
            from onlime.processors.photo import analyze_photo, extract_metadata

            meta = await extract_metadata(image_path)
            logger.info("engine.photo_exif", event_id=event_id, meta_keys=list(meta.keys()))

            if meta.get("taken_at"):
                raw.timestamp = meta["taken_at"]
                extra_fm["taken_at"] = meta["taken_at"].strftime("%Y-%m-%d %H:%M:%S")
            if meta.get("camera"):
                extra_fm["camera"] = meta["camera"]
            if meta.get("gps_lat") is not None:
                extra_fm["gps_lat"] = meta["gps_lat"]
                extra_fm["gps_lon"] = meta["gps_lon"]
            if meta.get("location"):
                extra_fm["location"] = meta["location"]
            if meta.get("width"):
                extra_fm["width"] = meta["width"]
                extra_fm["height"] = meta["height"]
            if meta.get("file_size_mb"):
                extra_fm["file_size_mb"] = meta["file_size_mb"]

            vision = await analyze_photo(image_path)
            logger.info("engine.photo_vision", event_id=event_id, title=vision.get("title"))
            full_text = vision.get("description", "")
            extra_fm["photo_description"] = full_text
            extra_fm["vision_title"] = vision.get("title", "사진")
            extra_fm["vision_tags"] = vision.get("tags", [])
            template_name = "photo.md.j2"
        except Exception:
            logger.exception("engine.photo_failed", event_id=event_id)

        return full_text, template_name

    async def _enrich_web(
        self, raw: RawEvent, extra_fm: dict[str, Any], event_id: str,
    ) -> tuple[str, str | None]:
        """Firecrawl/trafilatura extraction for web links.

        Returns (full_text, template_name).
        """
        from onlime.connectors.web import extract_urls, fetch_content

        full_text = raw.raw_content
        template_name: str | None = None

        urls = extract_urls(raw.raw_content)
        if not urls:
            return full_text, template_name

        try:
            web_result = await fetch_content(urls[0])
            web_source_type = web_result.get("source_type", "article")
            extra_fm["url"] = web_result["url"]
            extra_fm["source_type"] = web_source_type
            if web_result.get("title") and web_result["title"] != urls[0]:
                extra_fm["web_title"] = web_result["title"]
            if web_result["text"]:
                full_text = web_result["text"]
                if web_result.get("creator"):
                    extra_fm["creator"] = web_result["creator"]
                if web_result.get("published_at"):
                    extra_fm["publish_date"] = web_result["published_at"]
                if web_result.get("og_image"):
                    extra_fm["og_image"] = web_result["og_image"]
                if web_result.get("description"):
                    extra_fm["description"] = web_result["description"]
                if web_result.get("transcript"):
                    extra_fm["transcript"] = web_result["transcript"]
            template_name = "resource.md.j2"
            # Reclassify ContentType so categorizer routes correctly
            if web_source_type == "youtube":
                raw.content_type = ContentType.VIDEO
            elif web_source_type in (
                "article", "newsletter", "blog", "conversation",
                "research", "community",
            ):
                raw.content_type = ContentType.ARTICLE
            # Generate meaningful title for conversations with generic titles
            if web_source_type == "conversation":
                web_title = extra_fm.get("web_title", "")
                _generic = {"claude", "chatgpt", "shared chat", "shared conversation", ""}
                if (
                    not web_title
                    or web_title.lower().strip() in _generic
                    or "share" in web_title.lower()
                    or web_title == urls[0]
                ):
                    generated = await generate_title(full_text)
                    if generated:
                        extra_fm["web_title"] = generated
                # Remove boilerplate description from share pages
                extra_fm.pop("description", None)
            logger.info(
                "engine.web_done", event_id=event_id,
                url=urls[0], source_type=web_source_type,
            )
        except Exception:
            logger.exception("engine.web_failed", event_id=event_id, url=urls[0])

        return full_text, template_name

    async def _send_telegram_confirmation(
        self, chat_id: int, message_id: int | None,
        note_path: Any, vault_root: Any, event_id: str,
    ) -> None:
        """Send Telegram confirmation with Obsidian deep-link."""
        from html import escape as html_escape
        from urllib.parse import quote

        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.constants import ParseMode

        rel_path = note_path.relative_to(vault_root.expanduser())
        vault_name = vault_root.expanduser().name
        obsidian_file = str(rel_path.with_suffix("")).replace("\\", "/")

        link_url = (
            f"https://seetheeye-cdi.github.io/onlime-open/"
            f"?vault={quote(vault_name, safe='')}"
            f"&file={quote(obsidian_file, safe='/')}"
        )

        safe_path = html_escape(str(rel_path))
        html_text = f"저장했습니다\n📝 <code>{safe_path}</code>"
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📂 옵시디언에서 열기", url=link_url)]]
        )

        try:
            await self._telegram_app.bot.send_message(
                chat_id=chat_id, text=html_text,
                parse_mode=ParseMode.HTML, reply_to_message_id=message_id,
                disable_web_page_preview=True, reply_markup=keyboard,
            )
        except Exception:
            logger.warning("engine.telegram_link_failed", event_id=event_id)
            await self._telegram_app.bot.send_message(
                chat_id=chat_id,
                text=f"저장했습니다: `{rel_path}`\n{link_url}",
                reply_to_message_id=message_id,
                disable_web_page_preview=True,
            )

    async def _send_action_items_telegram(
        self, chat_id: int, action_items: list[dict], event_id: str,
    ) -> None:
        """Send action items as a Telegram message."""
        from telegram.constants import ParseMode

        lines = ["<b>액션 아이템:</b>"]
        for item in action_items:
            task_text = item["task"]
            owner = f" (담당: {item['owner']})" if item.get("owner") else ""
            lines.append(f"- {task_text}{owner}")

        text = "\n".join(lines)
        if len(text) > 4096:
            text = text[:4090] + "..."

        try:
            await self._telegram_app.bot.send_message(
                chat_id=chat_id, text=text,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.warning("engine.action_items_telegram_failed", event_id=event_id)

    async def _send_action_confirmation_request(
        self,
        chat_id: int,
        task_id: int,
        item: dict[str, Any],
        note_path: Any,
        vault_root: Any,
        event_id: str,
    ) -> None:
        """Ask the user before turning a TIRO-extracted candidate into real todos."""
        from html import escape as html_escape

        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.constants import ParseMode

        rel_path = note_path.relative_to(vault_root.expanduser())
        task = html_escape((item.get("task") or "").strip() or "내용 없음")
        owner = html_escape((item.get("owner") or "").strip() or "나/미정")
        due = html_escape((item.get("due_date") or "").strip() or "미정")
        source = html_escape(str(rel_path))
        text = (
            "<b>TIRO에서 할 일 후보를 찾았습니다.</b>\n"
            "이게 내가 할 일 맞나요?\n\n"
            f"<b>작업:</b> {task}\n"
            f"<b>담당:</b> {owner}\n"
            f"<b>기한:</b> {due}\n"
            f"<b>출처:</b> <code>{source}</code>\n\n"
            "승인하면 Obsidian todo와 Linear에 함께 추가합니다.\n"
            f"기한이나 작업이 부족하면 <code>todo:{task_id} 2026-07-03까지 구체적인 작업</code> 형식으로 답장해주세요."
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("투두 추가", callback_data=f"todo_add:{task_id}"),
            InlineKeyboardButton("아님", callback_data=f"todo_reject:{task_id}"),
        ]])
        try:
            await self._telegram_app.bot.send_message(
                chat_id=chat_id,
                text=text[:4096],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )
        except Exception:
            logger.warning(
                "engine.action_confirmation_telegram_failed",
                event_id=event_id,
                task_id=task_id,
            )

    async def _stage_action_confirmation_requests(
        self,
        action_items: list[dict[str, Any]],
        raw: RawEvent,
        note_path: Any,
        vault_root: Any,
        chat_id: int | None,
        event_id: str,
    ) -> None:
        """Persist TIRO action candidates and ask the owner to approve them."""
        target_chat_id = chat_id
        if target_chat_id is None:
            allowed = get_settings().telegram_bot.allowed_user_ids
            target_chat_id = allowed[0] if allowed else None

        for item in action_items:
            data = {
                **item,
                "source_note": note_path.stem,
                "source_note_path": str(note_path),
                "source_event_id": raw.id,
                "source_timestamp": raw.timestamp.isoformat(),
                "source_type": raw.source.value,
            }
            try:
                task_id = await self.state.enqueue_task(
                    "action_item", str(note_path), priority=3,
                )
                await self.state.update_action_item(
                    task_id,
                    data=data,
                    status="needs_confirmation",
                )
            except Exception:
                logger.warning(
                    "engine.action_confirmation_save_failed",
                    event_id=event_id,
                    task=(item.get("task") or "")[:80],
                )
                continue

            if target_chat_id and self._telegram_app:
                await self._send_action_confirmation_request(
                    target_chat_id,
                    task_id,
                    data,
                    note_path,
                    vault_root,
                    event_id,
                )
            else:
                logger.warning(
                    "engine.action_confirmation_no_telegram_target",
                    event_id=event_id,
                    task_id=task_id,
                )

    # ------------------------------------------------------------------
    # Main pipeline orchestrator
    # ------------------------------------------------------------------

    async def _process(self, event: dict[str, Any]) -> None:
        """Process a single event through the pipeline.

        Stages: Save → Enrich → Summarize → Categorize → Write → Confirm.
        """
        from onlime.connectors.progress import ProgressReporter
        from onlime.errors import humanize_error

        event_id = event.get("id", "unknown")
        logger.info("engine.processing", event_id=event_id)

        chat_id = event.pop("_telegram_chat_id", None)
        message_id = event.pop("_telegram_message_id", None)

        raw = _dict_to_raw_event(event)
        progress = await ProgressReporter.create(self._telegram_app, chat_id, message_id)

        # 1. Save to state DB (or allow retry of failed events)
        saved = await self.state.save_event(
            event_id=raw.id, source_type=raw.source.value,
            source_id=raw.id, connector_name=raw.source.value, payload=event,
        )
        if not saved:
            existing = await self.state.get_event(raw.id)
            if existing and existing["status"] == "pending" and existing["retry_count"] > 0:
                logger.info("engine.retry", event_id=event_id, attempt=existing["retry_count"])
            elif existing and existing["status"] == "failed" and existing["retry_count"] < 3:
                logger.info("engine.retry_failed", event_id=event_id, attempt=existing["retry_count"])
                await self.state.increment_retry(raw.id)
            else:
                logger.info("engine.duplicate", event_id=event_id)
                return

        await self.state.update_event_status(raw.id, "processing")

        try:
            full_text = raw.raw_content
            extra_fm: dict[str, Any] = {}
            template_name: str | None = None

            # 2. Content-type enrichment
            if raw.content_type == ContentType.PHOTO:
                await progress.update("📷 사진 분석 중...")
                full_text, template_name = await self._enrich_photo(
                    raw, extra_fm, event_id,
                )
            elif raw.content_type == ContentType.LINK:
                await progress.update("🌐 웹 콘텐츠 추출 중...")
                full_text, template_name = await self._enrich_web(
                    raw, extra_fm, event_id,
                )
            elif raw.content_type == ContentType.CONVERSATION:
                # Tiro already provides transcript + summary; no enrichment.
                await progress.update("🗣️ 대화 정리 중...")
                template_name = "tiro.md.j2"
                for _k in ("transcript", "tiro_summary", "web_url",
                           "duration_minutes", "content_hash"):
                    if raw.metadata.get(_k) is not None:
                        extra_fm[_k] = raw.metadata[_k]

            # 3. Summarize (skip for PHOTO — Vision result serves as summary)
            await progress.update("✍️ 요약 생성 중...")
            if raw.content_type == ContentType.PHOTO:
                summary = full_text
            else:
                prompt_type = "general"
                if raw.source in (SourceType.KAKAO, SourceType.SLACK):
                    prompt_type = "chat"
                elif raw.content_type == ContentType.CONVERSATION:
                    prompt_type = "voice_memo"  # meeting/conversation transcript
                elif raw.content_type in (ContentType.LINK, ContentType.ARTICLE, ContentType.VIDEO):
                    prompt_type = "article"
                summary = await summarize(full_text, prompt_type)

            if summary:
                summary = resolve_wikilinks(summary, self._name_index)

            # 3a. Extract action items (conversations, chat messages)
            action_items: list[dict] = []
            if raw.content_type in (ContentType.CONVERSATION, ContentType.MESSAGE) or \
               raw.source in (SourceType.KAKAO, SourceType.SLACK):
                try:
                    meeting_ctx = None
                    if raw.content_type == ContentType.CONVERSATION and raw.metadata.get("participants"):
                        meeting_ctx = {"attendees": raw.metadata["participants"]}
                    action_items = await extract_action_items(
                        full_text,
                        meeting_context=meeting_ctx,
                    )
                    if action_items:
                        logger.info("engine.action_items", event_id=event_id, count=len(action_items))
                except Exception:
                    logger.warning("engine.action_items_failed", event_id=event_id)

            # 4. Extract keywords
            keywords: list[str] = []
            if raw.content_type == ContentType.PHOTO:
                keywords = extra_fm.get("vision_tags", [])
                keywords = resolve_keywords(keywords, self._name_index)
            else:
                try:
                    from onlime.processors.keywords import extract_keywords, to_wikilinks
                    keywords = await extract_keywords(full_text)
                    keywords = resolve_keywords(keywords, self._name_index)
                    logger.info("engine.keywords", event_id=event_id, count=len(keywords))
                except Exception:
                    logger.warning("engine.keywords_failed", event_id=event_id)

            # 5. Categorize + build ProcessedEvent
            category = categorize(raw)
            title = extra_fm.get("web_title") or _make_title(raw)
            hashtags = extract_hashtags(raw.raw_content)
            hashtags.extend(raw.metadata.get("hashtags", []))
            people: list[str] = []

            if raw.content_type == ContentType.PHOTO:
                title = f"{extra_fm.get('vision_title', '사진')}-사진"
                logger.info("engine.photo_title", event_id=event_id, title=title)
            elif raw.content_type == ContentType.CONVERSATION:
                # Tiro: 'YYYY-MM-DD {제목}' (날짜 프리픽스로 충돌 방지 + 시간순 정렬),
                # 참석자 → People 해석 → People CRM 연결.
                topic = (raw.metadata.get("title") or "").strip() or _make_title(raw)
                title = f"{raw.timestamp.strftime('%Y-%m-%d')} {topic}"
                for name in raw.metadata.get("participants", []):
                    resolved = self._people_resolver.resolve(name) or name
                    if resolved and resolved not in people:
                        people.append(resolved)
                if people:
                    extra_fm["attendees"] = people
                logger.info("engine.tiro_title", event_id=event_id, title=title)

            if keywords:
                from onlime.processors.keywords import to_wikilinks
                extra_fm["keywords"] = to_wikilinks(keywords)

            if action_items:
                extra_fm["action_items"] = action_items

            processed = ProcessedEvent(
                raw_event_id=raw.id, title=title, summary=summary,
                full_text=full_text, category=category, timestamp=raw.timestamp,
                tags=list(set(hashtags)),
                people=self._people_resolver.resolve_people_list(people),
            )

            # People CRM integration (Phase 2 feature)
            if self._people_crm is not None and processed.people:
                _flags = getattr(get_settings(), "feature_flags", None)
                if _flags and getattr(_flags, "people_crm", False):
                    try:
                        await self._people_crm.record_interactions_for_event(
                            event_id=raw.id,
                            people=processed.people,
                            source_type=raw.source.value if hasattr(raw.source, "value") else str(raw.source),
                            timestamp=raw.timestamp.isoformat() if hasattr(raw.timestamp, "isoformat") else str(raw.timestamp),
                        )
                    except Exception:
                        logger.exception("engine.people_crm_failed", event_id=raw.id)

            # 6. Write to vault
            settings = get_settings()
            vault_root = settings.vault.root
            note_path = write_note(vault_root, category, processed, template_name, extra_fm)
            processed.vault_path = str(note_path)

            # 6a. Append to daily note
            if raw.content_type == ContentType.CONVERSATION:
                try:
                    time_str = raw.timestamp.strftime("%H:%M")
                    title_meta = (raw.metadata.get("title") or "").strip()
                    emoji = "📞" if title_meta.startswith("통화") else "🎙️"
                    note_link = f"[[{note_path.stem}]]"
                    # Skip markdown headers ('## 요약') when picking a preview line.
                    first_sentence = ""
                    for _ln in (summary or "").split("\n"):
                        _ln = _ln.strip()
                        if _ln and not _ln.startswith("#"):
                            first_sentence = _ln[:80]
                            break
                    entry = f"- {time_str} {emoji} {note_link} — {first_sentence}"
                    append_to_daily_note(vault_root, raw.timestamp, entry, note_link)
                except Exception:
                    logger.warning("engine.daily_note_failed", event_id=event_id)
            elif raw.content_type == ContentType.PHOTO:
                try:
                    time_str = raw.timestamp.strftime("%H:%M")
                    note_link = f"[[{note_path.stem}]]"
                    location = extra_fm.get("location", "").split(",")[0] if extra_fm.get("location") else ""
                    suffix = f" @ {location}" if location else ""
                    entry = f"- {time_str} 📷 {note_link}{suffix}"
                    append_to_daily_note(vault_root, raw.timestamp, entry, note_link)
                except Exception:
                    logger.warning("engine.daily_note_failed", event_id=event_id)
            elif raw.content_type in (ContentType.LINK, ContentType.ARTICLE, ContentType.VIDEO):
                try:
                    time_str = raw.timestamp.strftime("%H:%M")
                    note_link = f"[[{note_path.stem}]]"
                    first_sentence = summary.split("\n", 1)[0][:80] if summary else ""
                    if raw.content_type == ContentType.VIDEO:
                        emoji = "🎬"
                    elif raw.content_type == ContentType.ARTICLE:
                        emoji = "📰"
                    else:
                        emoji = "🔗"
                    entry = f"- {time_str} {emoji} {note_link} — {first_sentence}"
                    append_to_daily_note(vault_root, raw.timestamp, entry, note_link)
                except Exception:
                    logger.warning("engine.daily_note_link_failed", event_id=event_id)

            # 6b. Save action items. TIRO/conversation items require explicit approval
            # before they become real todos in Obsidian/Linear.
            if action_items:
                for item in action_items:
                    item["source_note"] = note_path.stem
                # Quality gate (PRD §9): normalize self-owner, drop past dues,
                # demote chores, collapse clear duplicates, tag ontology layer —
                # so confirmation cards / TaskFeed receive clean candidates.
                from onlime.processors.action_quality import apply_quality_gate
                action_items = apply_quality_gate(action_items)
                requires_confirmation = (
                    raw.source == SourceType.TIRO
                    or raw.content_type == ContentType.CONVERSATION
                )
                if requires_confirmation:
                    await self._stage_action_confirmation_requests(
                        action_items,
                        raw,
                        note_path,
                        vault_root,
                        chat_id,
                        event_id,
                    )
                else:
                    _flags = getattr(get_settings(), "feature_flags", None)
                    if (
                        _flags
                        and getattr(_flags, "action_lifecycle", False)
                        and self._action_lifecycle is not None
                    ):
                        try:
                            await self._action_lifecycle.insert_from_extraction(
                                items=action_items,
                                event_id=raw.id,
                                source_note_path=str(note_path),
                            )
                        except Exception:
                            logger.exception("engine.action_lifecycle_failed", event_id=event_id)
                    else:
                        try:
                            for item in action_items:
                                task_id = await self.state.enqueue_task(
                                    "action_item", str(note_path), priority=3,
                                )
                                await self.state.update_action_item(task_id, data=item)
                        except Exception:
                            logger.warning("engine.action_items_save_failed", event_id=event_id)
                    try:
                        from onlime.outputs.vault import append_to_daily_todo
                        append_to_daily_todo(vault_root, raw.timestamp, action_items)
                    except Exception:
                        logger.warning("engine.action_items_daily_failed", event_id=event_id)

            # 7. Update state
            await self.state.update_event_status(raw.id, "done", obsidian_path=str(note_path))
            logger.info("engine.done", event_id=event_id, vault_path=str(note_path))

            # 8. Send Telegram confirmation
            await progress.delete()
            if chat_id and self._telegram_app:
                await self._send_telegram_confirmation(
                    chat_id, message_id, note_path, vault_root, event_id,
                )
                # 8a. Send action item summary for non-confirmation flows.
                if action_items and not (
                    raw.source == SourceType.TIRO
                    or raw.content_type == ContentType.CONVERSATION
                ):
                    await self._send_action_items_telegram(
                        chat_id, action_items, event_id,
                    )

        except Exception as exc:
            await self.state.update_event_status(raw.id, "failed", error=str(exc))
            logger.exception("engine.failed", event_id=event_id)

            await progress.delete()
            if chat_id and self._telegram_app:
                await self._telegram_app.bot.send_message(
                    chat_id=chat_id, text=f"⚠️ {humanize_error(exc)}",
                    reply_to_message_id=message_id,
                )
