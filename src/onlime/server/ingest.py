"""HTTP ingest server for remote collectors (e.g. laptop Kakao -> Mac mini core)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import structlog
import uvicorn
from fastapi import FastAPI, HTTPException, Request

from onlime.config import get_settings
from onlime.outputs.vault import atomic_write

logger = structlog.get_logger()

_REQUIRED_EVENT_KEYS = {"id", "source", "content_type", "raw_content", "timestamp"}


def _normalize_events(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and "events" in payload:
        events = payload["events"]
    else:
        events = [payload]

    if not isinstance(events, list) or not events:
        raise HTTPException(status_code=400, detail="events must be a non-empty list")

    normalized: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            raise HTTPException(status_code=400, detail="each event must be an object")
        missing = sorted(_REQUIRED_EVENT_KEYS - set(event))
        if missing:
            raise HTTPException(status_code=400, detail=f"missing event keys: {', '.join(missing)}")
        normalized.append(event)
    return normalized


def build_ingest_app(
    queue: asyncio.Queue[dict[str, Any]],
    *,
    api_key: str,
    vault_root: Path,
    inbox_dir: str,
) -> FastAPI:
    app = FastAPI(title="Onlime Ingest", docs_url=None, redoc_url=None)
    inbox_root = (vault_root.expanduser() / inbox_dir).resolve()

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/ingest/events", status_code=202)
    async def ingest_events(request: Request) -> dict[str, int]:
        header_key = request.headers.get("X-Onlime-API-Key", "") or request.headers.get("X-Onlime-Ingest-Key", "")
        if api_key and header_key != api_key:
            raise HTTPException(status_code=401, detail="invalid api key")

        payload = await request.json()
        events = _normalize_events(payload)
        for event in events:
            await queue.put(event)

        logger.info("ingest.accepted", count=len(events))
        return {"accepted": len(events)}

    @app.post("/ingest/kakao-sync", status_code=202)
    async def ingest_kakao_sync(request: Request) -> dict[str, str]:
        header_key = request.headers.get("X-Onlime-API-Key", "") or request.headers.get("X-Onlime-Ingest-Key", "")
        if api_key and header_key != api_key:
            raise HTTPException(status_code=401, detail="invalid api key")

        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="payload must be an object")
        file_name = str(payload.get("file_name", "")).strip()
        content = str(payload.get("content", ""))
        if not file_name or not file_name.endswith(".md"):
            raise HTTPException(status_code=400, detail="file_name must be a .md filename")
        if Path(file_name).name != file_name:
            raise HTTPException(status_code=400, detail="file_name must not include path separators")

        target = (inbox_root / file_name).resolve()
        try:
            target.relative_to(inbox_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid target path") from exc

        atomic_write(target, content)
        logger.info("ingest.kakao_sync_upserted", file_name=file_name)
        return {"updated": file_name}

    return app


def create_ingest_app(queue: asyncio.Queue[dict[str, Any]], api_key: str) -> FastAPI:
    """Compatibility wrapper for tests/callers."""
    settings = get_settings()
    return build_ingest_app(
        queue,
        api_key=api_key,
        vault_root=settings.vault.root.expanduser(),
        inbox_dir=settings.vault.inbox_dir,
    )


class IngestServer:
    """Embedded uvicorn server that forwards accepted events into engine.queue."""

    def __init__(
        self,
        queue: asyncio.Queue[dict[str, Any]],
        *,
        host: str,
        port: int,
        api_key: str,
        vault_root: Path,
        inbox_dir: str,
    ) -> None:
        self._host = host
        self._port = port
        self._app = build_ingest_app(
            queue,
            api_key=api_key,
            vault_root=vault_root,
            inbox_dir=inbox_dir,
        )
        self._server = uvicorn.Server(
            uvicorn.Config(
                self._app,
                host=host,
                port=port,
                log_level="info",
                access_log=False,
            )
        )
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._server.serve())
        await asyncio.sleep(0)
        logger.info("ingest.started", host=self._host, port=self._port)

    async def stop(self) -> None:
        self._server.should_exit = True
        if self._task is not None:
            await self._task
            self._task = None
        logger.info("ingest.stopped", host=self._host, port=self._port)
