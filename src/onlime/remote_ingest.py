"""Remote ingest client with local spool/replay for split deployment."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import structlog

logger = structlog.get_logger()


class RemoteIngestSink:
    """Send remote payloads to the core daemon, spooling on failure."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        spool_dir: Path,
        request_timeout_seconds: float,
        api_key: str,
    ) -> None:
        self._events_url = endpoint_url.rstrip("/")
        if self._events_url.endswith("/ingest/events"):
            self._kakao_sync_url = self._events_url[: -len("/ingest/events")] + "/ingest/kakao-sync"
        else:
            self._kakao_sync_url = self._events_url.rstrip("/") + "/ingest/kakao-sync"
        self._spool_dir = spool_dir
        self._timeout = request_timeout_seconds
        self._api_key = api_key
        self._replay_task: asyncio.Task[None] | None = None

    async def _post(self, url: str, payload: dict[str, Any]) -> None:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                url,
                headers={
                    "X-Onlime-API-Key": self._api_key,
                    "X-Onlime-Ingest-Key": self._api_key,
                },
                json=payload,
            )
            resp.raise_for_status()

    def _spool_payload(self, kind: str, payload: dict[str, Any]) -> Path:
        self._spool_dir.mkdir(parents=True, exist_ok=True)
        suffix = payload.get("file_name") or payload.get("id") or kind
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(suffix))[:120]
        path = self._spool_dir / f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}_{kind}_{safe}.json"
        path.write_text(json.dumps({"kind": kind, "payload": payload}, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    async def submit(self, event: dict[str, Any]) -> None:
        payload = {"events": [event]}
        try:
            await self._post(self._events_url, payload)
            logger.info("remote_ingest.event_forwarded", event_id=event.get("id"))
        except Exception as exc:
            path = await asyncio.to_thread(self._spool_payload, "events", payload)
            logger.warning("remote_ingest.event_spooled", event_id=event.get("id"), path=str(path), error=str(exc))

    async def send(self, payload: dict[str, Any]) -> None:
        try:
            await self._post(self._kakao_sync_url, payload)
            logger.info("remote_ingest.kakao_sync_forwarded", file_name=payload.get("file_name"))
        except Exception as exc:
            path = await asyncio.to_thread(self._spool_payload, "kakao_sync", payload)
            logger.warning("remote_ingest.kakao_sync_spooled", file_name=payload.get("file_name"), path=str(path), error=str(exc))

    async def replay_pending_once(self, limit: int = 100) -> int:
        if not self._spool_dir.exists():
            return 0
        sent = 0
        for path in sorted(self._spool_dir.glob("*.json"))[:limit]:
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
                kind = envelope.get("kind")
                payload = envelope.get("payload")
                if kind == "events":
                    await self._post(self._events_url, payload)
                elif kind == "kakao_sync":
                    await self._post(self._kakao_sync_url, payload)
                else:
                    logger.warning("remote_ingest.unknown_spool_kind", path=str(path), kind=kind)
                    path.unlink(missing_ok=True)
                    continue
                path.unlink(missing_ok=True)
                sent += 1
            except Exception as exc:
                logger.warning("remote_ingest.replay_failed", path=str(path), error=str(exc))
                break
        if sent:
            logger.info("remote_ingest.replayed", count=sent)
        return sent

    def start_replay_loop(self, interval_seconds: int) -> None:
        self._replay_task = asyncio.create_task(self._replay_loop(interval_seconds))

    async def stop(self) -> None:
        if self._replay_task is not None:
            self._replay_task.cancel()
            try:
                await self._replay_task
            except asyncio.CancelledError:
                pass
            self._replay_task = None

    async def _replay_loop(self, interval_seconds: int) -> None:
        while True:
            try:
                await self.replay_pending_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("remote_ingest.replay_loop_failed")
            await asyncio.sleep(interval_seconds)


class RemoteIngestForwarder(RemoteIngestSink):
    """Backward-compatible name used by the runtime wiring."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        api_key: str,
        spool_dir: Path,
        timeout_seconds: float,
    ) -> None:
        super().__init__(
            endpoint_url=endpoint_url,
            spool_dir=spool_dir,
            request_timeout_seconds=timeout_seconds,
            api_key=api_key,
        )


class RemoteIngestFlushTask:
    """Periodic flusher for replaying spooled remote ingest payloads."""

    def __init__(self, forwarder: RemoteIngestForwarder, interval_seconds: int = 60) -> None:
        self.name = "remote_ingest_flush"
        self.interval_seconds = interval_seconds
        self._forwarder = forwarder
        self._task: asyncio.Task[None] | None = None

    async def start(self, store=None) -> None:
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            try:
                await self._forwarder.replay_pending_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("remote_ingest.flush_failed")
            await asyncio.sleep(self.interval_seconds)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
