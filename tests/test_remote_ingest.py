from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from onlime.remote_ingest import RemoteIngestForwarder
from onlime.server.ingest import create_ingest_app


def _event() -> dict:
    return {
        "id": "kakao:test:2026-04-13",
        "source": "kakao",
        "content_type": "message",
        "raw_content": "hello",
        "timestamp": "2026-04-13T12:00:00+09:00",
        "metadata": {"room": "test"},
    }


def test_ingest_events_requires_api_key(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "onlime.server.ingest.get_settings",
        lambda: type("S", (), {"vault": type("V", (), {"root": tmp_path, "inbox_dir": "1.INPUT/Inbox"})()})(),
    )
    queue: asyncio.Queue[dict] = asyncio.Queue()
    client = TestClient(create_ingest_app(queue, api_key="secret"))

    resp = client.post("/ingest/events", json={"events": [_event()]})
    assert resp.status_code == 401

    resp = client.post("/ingest/events", headers={"X-Onlime-API-Key": "secret"}, json={"events": [_event()]})
    assert resp.status_code == 202
    assert queue.qsize() == 1
    assert queue.get_nowait()["id"] == "kakao:test:2026-04-13"


def test_ingest_kakao_sync_upserts_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "onlime.server.ingest.get_settings",
        lambda: type("S", (), {"vault": type("V", (), {"root": tmp_path, "inbox_dir": "1.INPUT/Inbox"})()})(),
    )
    queue: asyncio.Queue[dict] = asyncio.Queue()
    client = TestClient(create_ingest_app(queue, api_key="secret"))

    resp = client.post(
        "/ingest/kakao-sync",
        headers={"X-Onlime-API-Key": "secret"},
        json={"file_name": "room.md", "content": "# room\n\nhello"},
    )
    assert resp.status_code == 202
    assert (tmp_path / "1.INPUT/Inbox/room.md").read_text(encoding="utf-8") == "# room\n\nhello"


@pytest.mark.asyncio
async def test_remote_forwarder_spools_and_replays(tmp_path):
    forwarder = RemoteIngestForwarder(
        endpoint_url="http://mini.local:8787/ingest/events",
        api_key="secret",
        spool_dir=tmp_path,
        timeout_seconds=1.0,
    )

    async def fail(url: str, payload: dict) -> None:
        raise RuntimeError("offline")

    forwarder._post = fail  # type: ignore[method-assign]
    await forwarder.submit(_event())
    spooled = sorted(tmp_path.glob("*.json"))
    assert len(spooled) == 1
    envelope = json.loads(spooled[0].read_text(encoding="utf-8"))
    assert envelope["kind"] == "events"

    seen: list[tuple[str, dict]] = []

    async def ok(url: str, payload: dict) -> None:
        seen.append((url, payload))

    forwarder._post = ok  # type: ignore[method-assign]
    replayed = await forwarder.replay_pending_once()
    assert replayed == 1
    assert not list(tmp_path.glob("*.json"))
    assert seen[0][0].endswith("/ingest/events")


@pytest.mark.asyncio
async def test_remote_forwarder_uses_kakao_sync_endpoint(tmp_path):
    forwarder = RemoteIngestForwarder(
        endpoint_url="http://mini.local:8787/ingest/events",
        api_key="secret",
        spool_dir=tmp_path,
        timeout_seconds=1.0,
    )

    seen: list[tuple[str, dict]] = []

    async def ok(url: str, payload: dict) -> None:
        seen.append((url, payload))

    forwarder._post = ok  # type: ignore[method-assign]
    await forwarder.send({"file_name": "room.md", "content": "# room"})
    assert seen[0][0].endswith("/ingest/kakao-sync")
