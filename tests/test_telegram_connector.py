from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import onlime.connectors.telegram as telegram_connector
from onlime.config import Settings
from onlime.connectors.telegram import TelegramConnector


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
