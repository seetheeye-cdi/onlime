"""HTTP ingest server + local spool transport for split-runtime deployment."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import structlog

from onlime.config import get_settings
from onlime.outputs.vault import atomic_write
from onlime.security.secrets import get_secret_or_env

logger = structlog.get_logger()


def load_ingest_token(required: bool = False) -> str:
    """Load shared ingest token from Keychain or env."""
    try:
        return get_secret_or_env("ingest-token", "ONLIME_INGEST_TOKEN")
    except RuntimeError:
        if required:
            raise
        return ""


def _spool_file_name(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest() + ".json"


class KakaoSyncRelay:
    """Relay consolidated Kakao sync files to a remote ingest endpoint with local spool fallback."""

    def __init__(self, remote_url: str, token: str, spool_dir: Path) -> None:
        self._remote_url = remote_url.rstrip("/")
        self._token = token
        self._spool_dir = spool_dir.expanduser()
        self._spool_dir.mkdir(parents=True, exist_ok=True)

    async def send(self, payload: dict[str, Any]) -> bool:
        """Try remote upsert; on failure, save locally for retry."""
        try:
            await self._post(payload)
            return True
        except Exception as exc:
            self._spool(payload)
            logger.warning("runtime.ingest_relay_spooled", error=str(exc), room=payload.get("room"))
            return False

    async def flush(self, limit: int = 50) -> int:
        """Flush pending spool files to the remote endpoint."""
        sent = 0
        for path in sorted(self._spool_dir.glob("*.json"))[:limit]:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                await self._post(payload)
                path.unlink()
                sent += 1
            except Exception as exc:
                logger.warning("runtime.ingest_relay_flush_failed", path=str(path), error=str(exc))
        if sent:
            logger.info("runtime.ingest_relay_flushed", count=sent)
        return sent

    async def _post(self, payload: dict[str, Any]) -> None:
        headers = {}
        if self._token:
            headers["X-Onlime-API-Key"] = self._token
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(f"{self._remote_url}/ingest/kakao-sync", json=payload, headers=headers)
            resp.raise_for_status()

    def _spool(self, payload: dict[str, Any]) -> None:
        path = self._spool_dir / _spool_file_name(payload)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class KakaoRelayFlushTask:
    """Small adapter task that periodically flushes Kakao relay spool."""

    name = "kakao_relay_flush"

    def __init__(self, relay: KakaoSyncRelay, interval_seconds: int = 60) -> None:
        from onlime.maintenance.base import BackgroundTask

        outer = self
        self._relay = relay

        class _Task(BackgroundTask):
            name = "kakao_relay_flush"

            async def run_once(self_inner) -> None:
                await outer._relay.flush()

        self._bg = _Task(interval_seconds)

    async def start(self, store=None) -> None:
        await self._bg.start(store)

    async def stop(self) -> None:
        await self._bg.stop()

    def status(self) -> dict[str, Any]:
        return self._bg.status()


class IngestServerTask:
    """Run a lightweight FastAPI server inside the core daemon for remote ingest."""

    name = "ingest_server"

    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    async def start(self, engine_queue: asyncio.Queue[dict[str, Any]]) -> None:
        from fastapi import FastAPI, Header, HTTPException
        import uvicorn

        token = load_ingest_token(required=False)
        settings = get_settings()
        vault_root = settings.vault.root.expanduser()
        inbox_dir = vault_root / settings.vault.inbox_dir
        inbox_dir.mkdir(parents=True, exist_ok=True)

        app = FastAPI()

        @app.get("/healthz")
        async def healthz() -> dict[str, str]:
            return {"status": "ok"}

        @app.post("/ingest/kakao-sync")
        async def ingest_kakao_sync(
            payload: dict[str, Any],
            x_onlime_ingest_token: str | None = Header(default=None),
        ) -> dict[str, Any]:
            if token and x_onlime_ingest_token != token:
                raise HTTPException(status_code=401, detail="invalid ingest token")
            room = str(payload.get("room", "")).strip() or "unnamed"
            file_name = str(payload.get("file_name", "")).strip() or f"{room}.md"
            content = str(payload.get("content", "") or "")
            path = inbox_dir / file_name
            changed = True
            if path.exists():
                existing = path.read_text(encoding="utf-8", errors="replace")
                changed = existing != content
            atomic_write(path, content)
            return {"ok": True, "changed": changed, "path": str(path.relative_to(vault_root))}

        @app.post("/ingest/event")
        async def ingest_event(
            payload: dict[str, Any],
            x_onlime_ingest_token: str | None = Header(default=None),
        ) -> dict[str, Any]:
            if token and x_onlime_ingest_token != token:
                raise HTTPException(status_code=401, detail="invalid ingest token")
            await engine_queue.put(payload)
            return {"ok": True, "event_id": payload.get("id")}

        config = uvicorn.Config(app, host=self._host, port=self._port, log_level="info")
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())
        logger.info("runtime.ingest_server_started", host=self._host, port=self._port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task
            self._task = None
        logger.info("runtime.ingest_server_stopped")
