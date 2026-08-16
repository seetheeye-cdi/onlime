"""Telegram bot connector using python-telegram-bot v21+ async."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime
from typing import Any

import structlog
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from onlime.config import get_settings
from onlime.connectors.base import BaseConnector
from onlime.connectors.registry import register
from onlime.models import ContentType, RawEvent, SourceType
from onlime.processors.categorizer import extract_hashtags
from onlime.security.secrets import get_secret_or_env

logger = structlog.get_logger()


def _is_authorized(user_id: int) -> bool:
    """Check if user is in the allowed list. Empty list = allow all."""
    allowed = get_settings().telegram_bot.allowed_user_ids
    return not allowed or user_id in allowed


async def _reply_unauthorized(update: Update) -> None:
    """Reply with a consistent auth failure message when possible."""
    if update.message:
        await update.message.reply_text("인증되지 않은 사용자입니다.")


def _detect_content_type(text: str) -> ContentType:
    """Detect if message contains a URL."""
    import re
    url_pattern = re.compile(r"https?://\S+", re.IGNORECASE)
    if url_pattern.search(text):
        return ContentType.LINK
    return ContentType.MESSAGE


_TODO_REPLY_RE = re.compile(r"^todo\s*:?\s*(?P<id>\d+)\s*:?\s*(?P<body>.+)$", re.I | re.S)
_TODO_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")


def _parse_todo_detail_reply(text: str) -> dict[str, Any] | None:
    """Parse `todo:123 2026-07-03까지 구체적인 작업` replies."""
    match = _TODO_REPLY_RE.match(text.strip())
    if not match:
        return None
    body = match.group("body").strip()
    date_match = _TODO_DATE_RE.search(body)
    if not date_match:
        return {"task_id": int(match.group("id")), "error": "missing_due_date"}
    due_date = date_match.group(1)
    try:
        datetime.strptime(due_date, "%Y-%m-%d").date()
    except ValueError:
        return {"task_id": int(match.group("id")), "error": "invalid_due_date"}
    task = (body[:date_match.start()] + body[date_match.end():]).strip()
    task = re.sub(r"\b(due|deadline)\b\s*[:：]?", "", task, flags=re.I)
    task = re.sub(r"(까지|기한\s*[:：]?)", "", task).strip(" \t\n:：,-")
    if task.startswith("에 "):
        task = task[2:].strip()
    return {"task_id": int(match.group("id")), "task": task, "due_date": due_date}


def _todo_detail_issue(item: dict[str, Any]) -> str | None:
    """Return why a candidate is not concrete enough to confirm, if any."""
    task = (item.get("task") or "").strip()
    due_date = (item.get("due_date") or "").strip()
    if not due_date or not _TODO_DATE_RE.fullmatch(due_date):
        return "기한을 YYYY-MM-DD 형식으로 정해야 합니다."
    try:
        datetime.strptime(due_date, "%Y-%m-%d")
    except ValueError:
        return "기한이 실제 날짜가 아닙니다."
    if len(task.replace(" ", "")) < 6:
        return "작업 내용이 너무 짧습니다."
    return None


def _todo_detail_request(task_id: int) -> str:
    return (
        f"구체적인 작업과 기한을 이렇게 보내주세요:\n"
        f"todo:{task_id} 2026-07-03까지 계약서 초안을 검토하고 수정 의견 보내기"
    )


def _build_raw_event(
    text: str,
    content_type: ContentType,
    user_id: int,
    username: str | None = None,
    file_path: str | None = None,
) -> RawEvent:
    """Build a RawEvent from a Telegram message."""
    hashtags = extract_hashtags(text)
    return RawEvent(
        id=str(uuid.uuid4()),
        source=SourceType.TELEGRAM,
        content_type=content_type,
        raw_content=text,
        timestamp=datetime.now(),
        metadata={
            "telegram_user_id": user_id,
            "telegram_username": username or "",
            "hashtags": hashtags,
            "file_path": file_path,
        },
    )


@register
class TelegramConnector(BaseConnector):
    """Push-based Telegram bot connector."""

    name = "telegram"

    def __init__(self) -> None:
        super().__init__()
        self._app: Application | None = None  # type: ignore[type-arg]
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._reply_futures: dict[str, asyncio.Future[str]] = {}
        self._vault_search: Any = None
        self._vault_graph: Any = None
        self._store: Any = None
        self._name_index: Any = None
        self._people_resolver: Any = None
        self._personal_context_store: Any = None
        self._people_crm: Any = None
        self._action_lifecycle: Any = None
        self._synthesizer: Any = None

    def set_vault_search(self, search: Any) -> None:
        """Inject vault search instance (called from cli.py)."""
        self._vault_search = search

    def set_vault_graph(self, graph: Any) -> None:
        """Inject vault graph instance (called from cli.py)."""
        self._vault_graph = graph

    def set_store(self, store: Any) -> None:
        """Inject state store for action item callbacks (called from cli.py)."""
        self._store = store

    def set_name_index(self, idx: Any) -> None:
        """Inject VaultNameIndex for read_note fuzzy matching (called from cli.py)."""
        self._name_index = idx

    def set_people_resolver(self, resolver: Any) -> None:
        """Inject PeopleResolver for person lookup (called from cli.py)."""
        self._people_resolver = resolver

    def set_personal_context_store(self, pc: Any) -> None:
        """Inject PersonalContextStore for LLM prompt injection (called from cli.py)."""
        self._personal_context_store = pc

    def set_people_crm(self, crm: Any) -> None:
        """Inject PeopleCRM for person interaction tracking (called from cli.py)."""
        self._people_crm = crm

    def set_action_lifecycle(self, al: Any) -> None:
        """Inject ActionLifecycle for task FSM (called from cli.py)."""
        self._action_lifecycle = al

    def set_synthesizer(self, syn: Any) -> None:
        """Inject Synthesizer for multi-note synthesis (called from cli.py)."""
        self._synthesizer = syn

    def fetch(self, **kwargs: Any) -> list:
        """Not used for push-based connector."""
        return []

    async def is_healthy(self) -> bool:
        if self._app is None or self._app.updater is None:
            return False
        return bool(self._app.updater.running)

    async def start(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Start the Telegram bot polling."""
        if self._app is not None:
            try:
                await self.stop()
            except Exception:
                pass
            self._app = None

        self._queue = queue
        token = get_secret_or_env("telegram-bot-token", "TELEGRAM_BOT_TOKEN")

        settings = get_settings()

        self._app = Application.builder().token(token).build()
        self._app.add_handler(CommandHandler("start", self._handle_start))
        self._app.add_handler(CommandHandler("clear", self._handle_clear))

        # Group message handler (collect only, no reply) — registered in handler group 1
        if settings.telegram_bot.group_sync_enabled:
            self._app.add_handler(
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & filters.ChatType.GROUPS,
                    self._handle_group_text,
                ),
                group=1,
            )

        self._app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text))
        self._app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self._handle_voice))
        self._app.add_handler(CallbackQueryHandler(self._handle_callback))

        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(drop_pending_updates=True)  # type: ignore[union-attr]
        logger.info("telegram.started")

    async def stop(self) -> None:
        """Stop the Telegram bot."""
        if self._app:
            await self._app.updater.stop()  # type: ignore[union-attr]
            await self._app.stop()
            await self._app.shutdown()
            logger.info("telegram.stopped")

    # --- Handlers ---

    async def _handle_start(self, update: Update, context: Any) -> None:
        """Handle /start command."""
        if not update.effective_user or not update.message:
            return
        if not _is_authorized(update.effective_user.id):
            await update.message.reply_text("인증되지 않은 사용자입니다.")
            return
        await update.message.reply_text(
            "안녕하세요! Onlime AI 비서입니다.\n"
            "- 자연어로 대화하면 AI 비서가 응답합니다\n"
            "- URL을 보내면 Vault에 저장합니다\n"
            "- #해시태그로 분류할 수 있어요\n"
            "- /clear 로 대화 이력을 초기화합니다"
        )

    async def _handle_clear(self, update: Update, context: Any) -> None:
        """Handle /clear command — reset conversation history."""
        if not update.effective_user or not update.message:
            return
        if not _is_authorized(update.effective_user.id):
            return
        from onlime.assistant import clear_history
        clear_history(update.effective_user.id)
        await update.message.reply_text("대화 이력을 초기화했습니다.")

    async def _handle_text(self, update: Update, context: Any) -> None:
        """Route text messages: URL/hashtag → vault save, else → AI assistant."""
        if not update.effective_user or not update.message or not update.message.text:
            return
        user_id = update.effective_user.id
        chat = update.message.chat
        authorized = _is_authorized(user_id)
        logger.info(
            "telegram.text_received",
            user=user_id,
            chat_id=chat.id if chat else None,
            chat_type=chat.type if chat else None,
            text_len=len(update.message.text),
            authorized=authorized,
        )
        if not authorized:
            logger.warning(
                "telegram.unauthorized_text",
                user=user_id,
                chat_id=chat.id if chat else None,
            )
            await _reply_unauthorized(update)
            return

        text = update.message.text
        if await self._handle_todo_detail_reply(update, text):
            return

        content_type = _detect_content_type(text)
        hashtags = extract_hashtags(text)

        # Route: URL or hashtag-prefixed → vault save pipeline
        if content_type == ContentType.LINK or hashtags:
            await self._save_to_vault(update, text, content_type)
        else:
            # Natural language → AI assistant
            await self._handle_assistant(update, text)

    async def _save_to_vault(
        self, update: Update, text: str, content_type: ContentType
    ) -> None:
        """Save content to vault via the engine pipeline (existing behavior)."""
        event = _build_raw_event(
            text=text,
            content_type=content_type,
            user_id=update.effective_user.id,  # type: ignore[union-attr]
            username=update.effective_user.username if update.effective_user else None,
        )

        event_dict = _event_to_dict(event)
        event_dict["_telegram_chat_id"] = update.message.chat_id  # type: ignore[union-attr]
        event_dict["_telegram_message_id"] = update.message.message_id  # type: ignore[union-attr]

        if self._queue:
            await self.emit(event_dict, self._queue)

        type_label = "링크" if content_type == ContentType.LINK else "텍스트"
        hashtags = event.metadata.get("hashtags", [])
        tag_str = f" [{', '.join(hashtags)}]" if hashtags else ""
        await update.message.reply_text(f"접수했습니다 ({type_label}{tag_str})")  # type: ignore[union-attr]
        logger.info("telegram.received", type=type_label, user=update.effective_user.id)  # type: ignore[union-attr]

    async def _handle_assistant(self, update: Update, text: str) -> None:
        """Handle natural language conversation via Claude tool-use."""
        from onlime.assistant import handle_assistant_message

        chat_id = update.message.chat_id  # type: ignore[union-attr]
        user_id = update.effective_user.id  # type: ignore[union-attr]
        logger.info("telegram.assistant_started", user=user_id, chat_id=chat_id, text_len=len(text))

        # Send typing indicator
        await update.message.chat.send_action("typing")  # type: ignore[union-attr]

        try:
            reply = await handle_assistant_message(
                chat_id=user_id,
                text=text,
                vault_search=self._vault_search,
                engine_queue=self._queue,
                vault_graph=self._vault_graph,
                store=self._store,
                name_index=self._name_index,
                people_resolver=self._people_resolver,
                personal_context_store=self._personal_context_store,
                people_crm=self._people_crm,
                action_lifecycle=self._action_lifecycle,
                synthesizer=self._synthesizer,
            )
            if reply:
                # Split long messages (Telegram 4096 char limit)
                for chunk in _split_message(reply):
                    await update.message.reply_text(chunk)  # type: ignore[union-attr]
            else:
                await update.message.reply_text("응답을 생성할 수 없습니다.")  # type: ignore[union-attr]
        except Exception as exc:
            logger.exception("telegram.assistant_error", user=user_id)
            from onlime.errors import humanize_error
            await update.message.reply_text(f"⚠️ {humanize_error(exc)}")  # type: ignore[union-attr]

    async def _handle_todo_detail_reply(self, update: Update, text: str) -> bool:
        """Handle concrete due-date/task replies for pending TIRO todo candidates."""
        if not text.strip().lower().startswith("todo"):
            return False
        if not update.message:
            return True
        parsed = _parse_todo_detail_reply(text)
        if not parsed:
            await update.message.reply_text("형식을 확인해주세요.\n" + _todo_detail_request(0))
            return True
        task_id = parsed["task_id"]
        if parsed.get("error"):
            await update.message.reply_text(_todo_detail_request(task_id))
            return True
        task = (parsed.get("task") or "").strip()
        if not task:
            await update.message.reply_text(_todo_detail_request(task_id))
            return True
        message = await self._approve_action_candidate(
            task_id,
            data_override={"task": task, "due_date": parsed["due_date"]},
        )
        await update.message.reply_text(message)
        return True

    async def _approve_action_candidate(
        self,
        task_id: int,
        *,
        data_override: dict[str, Any] | None = None,
    ) -> str:
        """Turn a confirmed candidate into action_lifecycle + Obsidian + Linear."""
        if not self._store:
            return "상태 저장소가 초기화되지 않았습니다."
        row = await self._store.get_action_item(task_id)
        if not row:
            return "할 일 후보를 찾을 수 없습니다."
        status = row.get("status")
        if status == "done":
            return "이미 추가된 할 일입니다."
        if status == "rejected":
            return "이미 제외한 후보입니다."
        if status not in {"needs_confirmation", "linear_failed"}:
            return "확인 대기 중인 할 일 후보가 아닙니다."

        data = dict(row.get("data") or {})
        if data_override:
            data.update(data_override)

        detail_issue = _todo_detail_issue(data)
        if detail_issue:
            await self._store.update_action_item(task_id, data=data, status=status)
            return f"{detail_issue}\n{_todo_detail_request(task_id)}"

        action_task_id = data.get("action_task_id")
        if not action_task_id:
            try:
                if self._action_lifecycle:
                    ids = await self._action_lifecycle.insert_from_extraction(
                        items=[data],
                        event_id=data.get("source_event_id") or "",
                        source_note_path=data.get("source_note_path"),
                    )
                    action_task_id = ids[0] if ids else None
                else:
                    owner = (data.get("owner") or "").strip() or None
                    if owner and owner.lower() in {"나", "self", "me", "i", "본인"}:
                        owner = None
                    action_task_id = await self._store.insert_action(
                        task_text=(data.get("task") or "").strip(),
                        owner=owner,
                        source_event_id=data.get("source_event_id"),
                        source_note_path=data.get("source_note_path"),
                        due_at=data.get("due_date") or None,
                        notes=data.get("context") or None,
                    )
                if action_task_id:
                    data["action_task_id"] = action_task_id
            except Exception as exc:
                logger.exception("telegram.todo_action_insert_failed", task_id=task_id)
                await self._store.update_action_item(
                    task_id,
                    data=data,
                    status="needs_confirmation",
                    error=str(exc),
                )
                return "할 일 DB 추가에 실패했습니다. 로그를 확인해주세요."

        if not data.get("obsidian_done"):
            try:
                from onlime.outputs.vault import append_to_daily_todo

                ts_raw = data.get("source_timestamp")
                try:
                    ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    ts = datetime.now()
                append_to_daily_todo(get_settings().vault.root, ts, [data])
                data["obsidian_done"] = True
            except Exception as exc:
                logger.exception("telegram.todo_obsidian_failed", task_id=task_id)
                await self._store.update_action_item(
                    task_id,
                    data=data,
                    status="needs_confirmation",
                    error=str(exc),
                )
                return "Obsidian todo 추가에 실패했습니다. 로그를 확인해주세요."

        from onlime.outputs.linear import create_issue_for_action_item

        linear_result = await create_issue_for_action_item(
            data,
            source_note=data.get("source_note"),
        )
        if linear_result.get("created"):
            issue = linear_result.get("issue") or {}
            data["linear_id"] = issue.get("identifier")
            data["linear_uuid"] = issue.get("id")
            data["linear_url"] = issue.get("url")
            data["confirmed_at"] = datetime.now().isoformat()
            await self._store.update_action_item(
                task_id,
                data=data,
                status="done",
                completed=True,
            )
            linear_label = data.get("linear_id") or data.get("linear_url") or "생성됨"
            return f"추가했습니다.\n- Obsidian: 추가됨\n- Linear: {linear_label}"

        data["linear_error"] = linear_result.get("error")
        data["linear_skip"] = linear_result.get("skipped")
        await self._store.update_action_item(
            task_id,
            data=data,
            status="linear_failed",
            error=data.get("linear_error") or data.get("linear_skip"),
        )
        reason = data.get("linear_error") or data.get("linear_skip") or "unknown"
        return (
            "Obsidian에는 추가했지만 Linear 생성이 완료되지 않았습니다.\n"
            f"- 이유: {reason}\n"
            f"- 설정을 고친 뒤 같은 후보를 다시 승인하거나 `{_todo_detail_request(task_id)}` 형식으로 다시 보내주세요."
        )

    async def _handle_callback(self, update: Update, context: Any) -> None:
        """Handle inline keyboard callback queries (e.g. action item completion)."""
        query = update.callback_query
        if not query or not query.data:
            return
        if not query.from_user:
            return
        if not _is_authorized(query.from_user.id):
            logger.warning("telegram.unauthorized_callback", user=query.from_user.id, data=query.data)
            await query.answer("인증되지 않은 사용자입니다.")
            return

        data = query.data
        if data.startswith("done:"):
            task_id_str = data[5:]
            try:
                task_id = int(task_id_str)
            except ValueError:
                await query.answer("잘못된 task ID입니다.")
                return

            if self._store:
                success = await self._store.complete_action_item(task_id)
                if success:
                    await query.answer("완료 처리했습니다!")
                    # Update the button text to show completion
                    try:
                        old_text = query.message.text or ""
                        await query.message.edit_text(f"{old_text}\n\n완료됨")
                    except Exception:
                        pass
                else:
                    await query.answer("할 일을 찾을 수 없습니다.")
            else:
                await query.answer("상태 저장소가 초기화되지 않았습니다.")
        elif data.startswith("todo_add:"):
            task_id_str = data[len("todo_add:"):]
            try:
                task_id = int(task_id_str)
            except ValueError:
                await query.answer("잘못된 후보 ID입니다.")
                return
            message = await self._approve_action_candidate(task_id)
            await query.answer("처리했습니다.")
            try:
                await query.message.edit_text(f"{query.message.text or ''}\n\n{message}")
            except Exception:
                pass
        elif data.startswith("todo_reject:"):
            task_id_str = data[len("todo_reject:"):]
            try:
                task_id = int(task_id_str)
            except ValueError:
                await query.answer("잘못된 후보 ID입니다.")
                return
            if self._store:
                row = await self._store.get_action_item(task_id)
                if not row:
                    await query.answer("할 일 후보를 찾을 수 없습니다.")
                    return
                data_payload = dict(row.get("data") or {})
                await self._store.update_action_item(
                    task_id,
                    data=data_payload,
                    status="rejected",
                    completed=True,
                )
                await query.answer("추가하지 않았습니다.")
                try:
                    await query.message.edit_text(f"{query.message.text or ''}\n\n추가하지 않음")
                except Exception:
                    pass
            else:
                await query.answer("상태 저장소가 초기화되지 않았습니다.")
        else:
            await query.answer()

    async def _handle_group_text(self, update: Update, context: Any) -> None:
        """Collect group messages into DB for periodic digest. No reply."""
        msg = update.message
        if not msg or not msg.text or not msg.chat:
            return
        chat = msg.chat
        if chat.type not in ("group", "supergroup"):
            return
        allowed = get_settings().telegram_bot.allowed_group_ids
        if allowed and chat.id not in allowed:
            return
        if not self._store:
            return

        user = update.effective_user
        user_name = (
            user.full_name if user else
            (msg.sender_chat.title if msg.sender_chat else "unknown")
        )
        ts = msg.date.isoformat() if msg.date else datetime.now().isoformat()
        group_name = chat.title or str(chat.id)

        try:
            await self._store.save_group_message(
                group_id=chat.id,
                group_name=group_name,
                user_name=user_name,
                text=msg.text,
                ts=ts,
            )
        except Exception:
            logger.exception("telegram.group_save_failed", group=chat.id)

    async def _handle_voice(self, update: Update, context: Any) -> None:
        """음성 메모는 더 이상 로컬 STT로 처리하지 않는다 — Tiro로 안내.

        모든 녹음·통화는 Tiro가 녹음·전사하고 Onlime이 Tiro에서 수집한다.
        """
        if not update.effective_user or not update.message:
            return
        if not _is_authorized(update.effective_user.id):
            await _reply_unauthorized(update)
            return
        await update.message.reply_text(
            "🎙️ 음성·통화 녹음은 이제 Tiro 앱으로 녹음하시면 자동 전사되어 "
            "Obsidian에 차곡차곡 쌓입니다."
        )
        logger.info("telegram.voice_redirected_to_tiro", user=update.effective_user.id)


def _event_to_dict(event: RawEvent) -> dict[str, Any]:
    """Serialize RawEvent to dict for the engine queue."""
    return {
        "id": event.id,
        "source": event.source.value,
        "content_type": event.content_type.value,
        "raw_content": event.raw_content,
        "timestamp": event.timestamp.isoformat(),
        "metadata": event.metadata,
    }


def _split_message(text: str, max_len: int = 4096) -> list[str]:
    """Split text into chunks that fit Telegram's message length limit."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        # Try to split at last newline before limit
        cut = text.rfind("\n", 0, max_len)
        if cut <= 0:
            cut = max_len
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks
