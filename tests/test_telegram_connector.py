from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import onlime.connectors.telegram as telegram_connector
from onlime.config import Settings
from onlime.connectors.telegram import TelegramConnector
from onlime.state.store import StateStore


class FakeChat:
    def __init__(self, chat_id: int = 1, chat_type: str = "private") -> None:
        self.id = chat_id
        self.type = chat_type
        self.actions: list[str] = []

    async def send_action(self, action: str) -> None:
        self.actions.append(action)


class FakeMessage:
    def __init__(self, text: str, chat: FakeChat | None = None) -> None:
        self.text = text
        self.chat = chat or FakeChat()
        self.chat_id = self.chat.id
        self.message_id = 99
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


def _settings(*, allowed_user_ids: list[int]) -> Settings:
    settings = Settings()
    settings.telegram_bot.allowed_user_ids = allowed_user_ids
    return settings


async def _make_store(tmp_path) -> StateStore:
    store = StateStore(tmp_path / "state.db")
    await store.open()
    return store


async def _stage_candidate(store: StateStore, data: dict) -> int:
    task_id = await store.enqueue_task("action_item", data.get("source_note_path", "meeting.md"), priority=3)
    await store.update_action_item(task_id, data=data, status="needs_confirmation")
    return task_id


@pytest.mark.asyncio
async def test_handle_text_replies_for_unauthorized_user(monkeypatch):
    monkeypatch.setattr(telegram_connector, "get_settings", lambda: _settings(allowed_user_ids=[123]))

    connector = TelegramConnector()
    message = FakeMessage("안녕")
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=999, username="blocked"),
        message=message,
    )

    await connector._handle_text(update, context=None)

    assert message.replies == ["인증되지 않은 사용자입니다."]
    assert message.chat.actions == []


@pytest.mark.asyncio
async def test_handle_text_runs_assistant_for_authorized_user(monkeypatch):
    monkeypatch.setattr(telegram_connector, "get_settings", lambda: _settings(allowed_user_ids=[123]))

    async def fake_handle_assistant_message(**kwargs):
        assert kwargs["chat_id"] == 123
        assert kwargs["text"] == "안녕"
        return "응답입니다."

    import onlime.assistant as assistant

    monkeypatch.setattr(assistant, "handle_assistant_message", fake_handle_assistant_message)

    connector = TelegramConnector()
    message = FakeMessage("안녕")
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=123, username="allowed"),
        message=message,
    )

    await connector._handle_text(update, context=None)

    assert message.chat.actions == ["typing"]
    assert message.replies == ["응답입니다."]


# ---------------------------------------------------------------------------
# is_healthy() — before/after start/stop lifecycle
# ---------------------------------------------------------------------------

async def test_is_healthy_returns_false_before_start():
    connector = TelegramConnector()
    assert await connector.is_healthy() is False


async def test_is_healthy_returns_false_when_app_is_none():
    connector = TelegramConnector()
    connector._app = None
    assert await connector.is_healthy() is False


async def test_is_healthy_returns_false_when_updater_not_running():
    connector = TelegramConnector()
    fake_updater = SimpleNamespace(running=False)
    connector._app = SimpleNamespace(updater=fake_updater)
    assert await connector.is_healthy() is False


async def test_is_healthy_returns_true_when_updater_running():
    connector = TelegramConnector()
    fake_updater = SimpleNamespace(running=True)
    connector._app = SimpleNamespace(updater=fake_updater)
    assert await connector.is_healthy() is True


async def test_is_healthy_returns_false_when_updater_is_none():
    connector = TelegramConnector()
    connector._app = SimpleNamespace(updater=None)
    assert await connector.is_healthy() is False


# ---------------------------------------------------------------------------
# Idempotent start() — calling start() twice must not raise
# ---------------------------------------------------------------------------

async def test_start_is_idempotent(monkeypatch):
    """Calling start() a second time stops the old app and starts fresh."""
    import onlime.connectors.telegram as tg_mod
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr(tg_mod, "get_secret_or_env", lambda *_: "fake-token")
    monkeypatch.setattr(tg_mod, "get_settings", lambda: _settings(allowed_user_ids=[]))

    # Build a fake Application that tracks lifecycle calls
    stop_calls: list[str] = []

    def _make_fake_app():
        fake_updater = MagicMock()
        fake_updater.running = True
        fake_updater.stop = AsyncMock(side_effect=lambda: stop_calls.append("updater.stop"))
        fake_updater.start_polling = AsyncMock()

        fake_app = MagicMock()
        fake_app.updater = fake_updater
        fake_app.initialize = AsyncMock()
        fake_app.start = AsyncMock()
        fake_app.stop = AsyncMock(side_effect=lambda: stop_calls.append("app.stop"))
        fake_app.shutdown = AsyncMock(side_effect=lambda: stop_calls.append("app.shutdown"))
        fake_app.add_handler = MagicMock()
        return fake_app

    apps_created: list = []

    class FakeBuilder:
        def token(self, t):
            return self
        def build(self):
            app = _make_fake_app()
            apps_created.append(app)
            return app

    import telegram.ext as tg_ext
    monkeypatch.setattr(tg_ext.Application, "builder", staticmethod(lambda: FakeBuilder()))

    connector = TelegramConnector()
    q = asyncio.Queue()

    await connector.start(q)
    assert len(apps_created) == 1

    # Second call: must stop old app and create a new one without raising
    await connector.start(q)
    assert len(apps_created) == 2
    assert "updater.stop" in stop_calls
    assert "app.stop" in stop_calls


async def test_start_sets_queue(monkeypatch):
    """After start(), _queue is populated."""
    import onlime.connectors.telegram as tg_mod
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr(tg_mod, "get_secret_or_env", lambda *_: "fake-token")
    monkeypatch.setattr(tg_mod, "get_settings", lambda: _settings(allowed_user_ids=[]))

    fake_updater = MagicMock()
    fake_updater.running = True
    fake_updater.start_polling = AsyncMock()

    fake_app = MagicMock()
    fake_app.updater = fake_updater
    fake_app.initialize = AsyncMock()
    fake_app.start = AsyncMock()
    fake_app.add_handler = MagicMock()

    class FakeBuilder:
        def token(self, t):
            return self
        def build(self):
            return fake_app

    import telegram.ext as tg_ext
    monkeypatch.setattr(tg_ext.Application, "builder", staticmethod(lambda: FakeBuilder()))

    connector = TelegramConnector()
    q: asyncio.Queue[dict] = asyncio.Queue()
    await connector.start(q)

    assert connector._queue is q


def test_parse_todo_detail_reply_extracts_id_due_date_and_task():
    parsed = telegram_connector._parse_todo_detail_reply(
        "todo:123 2026-07-03까지 계약서 초안을 검토하고 수정 의견 보내기"
    )

    assert parsed == {
        "task_id": 123,
        "task": "계약서 초안을 검토하고 수정 의견 보내기",
        "due_date": "2026-07-03",
    }


def test_todo_detail_issue_requires_exact_due_date():
    assert telegram_connector._todo_detail_issue({
        "task": "계약서 초안을 검토하고 수정 의견 보내기",
        "due_date": "",
    }) == "기한을 YYYY-MM-DD 형식으로 정해야 합니다."
    assert telegram_connector._todo_detail_issue({
        "task": "계약서 초안을 검토하고 수정 의견 보내기",
        "due_date": "2026-07-03",
    }) is None


@pytest.mark.asyncio
async def test_approve_action_candidate_adds_action_obsidian_and_linear(tmp_path, monkeypatch):
    settings = _settings(allowed_user_ids=[123])
    settings.vault.root = tmp_path
    monkeypatch.setattr(telegram_connector, "get_settings", lambda: settings)

    import onlime.outputs.linear as linear_mod
    import onlime.outputs.vault as vault_mod

    linear_calls: list[dict] = []

    async def fake_create_issue_for_action_item(action, *, source_note=None):
        linear_calls.append({"action": action, "source_note": source_note})
        return {
            "created": True,
            "issue": {"id": "uuid-1", "identifier": "ON-1", "url": "https://linear.app/on/ON-1"},
        }

    appended: list[dict] = []

    def fake_append_to_daily_todo(vault_root, ts, items):
        appended.append({"vault_root": vault_root, "ts": ts, "items": items})
        return tmp_path / "daily.md"

    monkeypatch.setattr(linear_mod, "create_issue_for_action_item", fake_create_issue_for_action_item)
    monkeypatch.setattr(vault_mod, "append_to_daily_todo", fake_append_to_daily_todo)

    store = await _make_store(tmp_path)
    try:
        task_id = await _stage_candidate(store, {
            "task": "계약서 초안을 검토하고 수정 의견 보내기",
            "owner": "나",
            "due_date": "2026-07-03",
            "source_note": "2026-06-30 통화",
            "source_note_path": str(tmp_path / "meeting.md"),
            "source_event_id": "tiro-1",
            "source_timestamp": "2026-06-30T09:00:00",
        })
        connector = TelegramConnector()
        connector.set_store(store)

        message = await connector._approve_action_candidate(task_id)

        assert "추가했습니다." in message
        row = await store.get_action_item(task_id)
        assert row is not None
        assert row["status"] == "done"
        assert row["data"]["linear_id"] == "ON-1"
        assert row["data"]["obsidian_done"] is True
        actions = await store.get_actions_by_state("open")
        assert len(actions) == 1
        assert actions[0]["task_text"] == "계약서 초안을 검토하고 수정 의견 보내기"
        assert actions[0]["due_at"] == "2026-07-03"
        assert appended[0]["items"][0]["source_note"] == "2026-06-30 통화"
        assert linear_calls[0]["source_note"] == "2026-06-30 통화"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_approve_action_candidate_keeps_linear_failed_retryable(tmp_path, monkeypatch):
    settings = _settings(allowed_user_ids=[123])
    settings.vault.root = tmp_path
    monkeypatch.setattr(telegram_connector, "get_settings", lambda: settings)

    import onlime.outputs.linear as linear_mod
    import onlime.outputs.vault as vault_mod

    def fake_append_to_daily_todo(vault_root, ts, items):
        return tmp_path / "daily.md"

    async def fake_linear_failed(action, *, source_note=None):
        return {"created": False, "error": "api down"}

    monkeypatch.setattr(vault_mod, "append_to_daily_todo", fake_append_to_daily_todo)
    monkeypatch.setattr(linear_mod, "create_issue_for_action_item", fake_linear_failed)

    store = await _make_store(tmp_path)
    try:
        task_id = await _stage_candidate(store, {
            "task": "투자자에게 업데이트 메일 보내기",
            "owner": "",
            "due_date": "2026-07-04",
            "source_note": "2026-06-30 통화",
            "source_note_path": str(tmp_path / "meeting.md"),
            "source_event_id": "tiro-2",
            "source_timestamp": "2026-06-30T09:00:00",
        })
        connector = TelegramConnector()
        connector.set_store(store)

        message = await connector._approve_action_candidate(task_id)

        assert "Linear 생성이 완료되지 않았습니다" in message
        row = await store.get_action_item(task_id)
        assert row is not None
        assert row["status"] == "linear_failed"
        assert row["data"]["linear_error"] == "api down"
        assert row["data"]["obsidian_done"] is True
        assert row["data"]["action_task_id"]

        async def fake_linear_ok(action, *, source_note=None):
            return {
                "created": True,
                "issue": {"id": "uuid-2", "identifier": "ON-2", "url": "https://linear.app/on/ON-2"},
            }

        monkeypatch.setattr(linear_mod, "create_issue_for_action_item", fake_linear_ok)
        retry_message = await connector._approve_action_candidate(task_id)

        assert "추가했습니다." in retry_message
        row = await store.get_action_item(task_id)
        assert row is not None
        assert row["status"] == "done"
        actions = await store.get_actions_by_state("open")
        assert len(actions) == 1
    finally:
        await store.close()
