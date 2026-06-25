"""Base connector ABC and ConnectorResult dataclass."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

from onlime.security.log_sanitize import sanitize_exc

logger = structlog.get_logger()


@dataclass
class ConnectorResult:
    """Normalized data returned by all connectors."""

    source_id: str
    source_type: str
    connector_name: str
    timestamp: datetime
    title: str
    content: str = ""
    participants: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    duration_minutes: float | None = None
    raw: dict = field(default_factory=dict, repr=False)
    content_type: str = "message"
    file_path: str | None = None
    hashtags: list[str] = field(default_factory=list)


class BaseConnector(ABC):
    """Abstract base for all data source connectors.

    Supports both sync (fetch) and async (start/stop) lifecycle.
    Push-based connectors override start/stop; pull-based override fetch.
    """

    name: str = ""

    def __init__(self) -> None:
        self._lifecycle_lock = asyncio.Lock()

    @abstractmethod
    def fetch(self, **kwargs: Any) -> list[ConnectorResult]:
        ...

    async def start(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Start a long-running push-based connector. Override in subclasses."""
        pass

    async def stop(self) -> None:
        """Stop the connector gracefully. Override in subclasses."""
        pass

    async def restart(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Atomically stop then start under the lifecycle lock."""
        async with self._lifecycle_lock:
            try:
                await self.stop()
            except Exception as exc:
                logger.warning(
                    "connector.stop_during_restart_failed",
                    connector=self.name,
                    error=sanitize_exc(exc),
                )
            await self.start(queue)

    async def is_healthy(self) -> bool:
        """Return True if the connector is alive and processing.

        Default: assume healthy if start() didn't raise. Subclasses with
        long-running tasks (polling loops, websockets) should override.
        """
        return True

    async def emit(self, event: dict[str, Any], queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Push an event to the Engine queue."""
        await queue.put(event)
        logger.debug("connector.emitted", connector=self.name, event_id=event.get("id"))

    def is_available(self) -> bool:
        return True
