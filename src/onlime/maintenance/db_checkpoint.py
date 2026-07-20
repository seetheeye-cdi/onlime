"""Background task: periodic WAL checkpoint for the aiosqlite state database."""

from __future__ import annotations

from pathlib import Path

import aiosqlite
import structlog

from onlime.config import get_settings
from onlime.maintenance.base import BackgroundTask

logger = structlog.get_logger()


class DBCheckpointTask(BackgroundTask):
    """Hourly PASSIVE checkpoint that keeps the WAL file from growing unbounded.

    PASSIVE (vs TRUNCATE) checkpoints only pages that can be written without
    blocking active readers/writers — safe for a live daemon with long-lived
    connections. If `busy>0` repeatedly, investigate which reader is holding
    a stale snapshot.
    """

    name = "db_checkpoint"

    def __init__(self, interval_seconds: int = 3600) -> None:
        super().__init__(interval_seconds)

    async def run_once(self) -> None:
        settings = get_settings()
        db_path: Path = settings.state.db_path

        try:
            async with aiosqlite.connect(db_path) as db:
                cursor = await db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                row = await cursor.fetchone()
                # row = (busy, log_pages, checkpointed_pages)
                busy, log_pages, checkpointed = (row or (0, 0, 0))

            wal_path = db_path.with_suffix(".db-wal")
            wal_size = wal_path.stat().st_size if wal_path.exists() else 0

            logger.info(
                "db_checkpoint.done",
                busy=busy,
                log_pages=log_pages,
                checkpointed=checkpointed,
                wal_bytes=wal_size,
            )
        except Exception as exc:
            logger.error("db_checkpoint.failed", error=str(exc))
