"""Connector watchdog — polls connector health every 60 s and revives dead ones."""

from __future__ import annotations

import asyncio
import collections
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

import structlog

from onlime.maintenance.base import BackgroundTask
from onlime.security.log_sanitize import sanitize_exc

logger = structlog.get_logger()

_RETRY_DELAYS = (2, 4, 8)  # seconds between restart attempts (3 total)

# Circuit breaker thresholds
_CB_MAX_ATTEMPTS = 5          # opens circuit after this many restarts in the window
_CB_WINDOW_SECONDS = 3600.0   # rolling 1-hour window
_CB_COOLDOWN_SECONDS = 900.0  # 15-minute cooldown when circuit is open

# Type alias for the optional post-start wiring callback
OnStartCallback = Callable[[Any], Coroutine[Any, Any, None]]


@dataclass
class _ConnectorState:
    connector: Any
    label: str
    queue: asyncio.Queue[dict[str, Any]]
    on_start: OnStartCallback | None = None
    # rolling timestamps of restart attempts within the CB window
    attempts: collections.deque[float] = field(
        default_factory=lambda: collections.deque()
    )
    # monotonic time after which circuit re-allows a probe; None = closed
    circuit_open_until: float | None = None


class ConnectorWatchdog(BackgroundTask):
    """Background task that watches push-based connectors and restarts dead ones.

    Circuit breaker: 5 restarts in 1 hour → 15-minute cooldown per connector.
    Shutdown guard: checks shutdown_event before every restart attempt.
    """

    name = "connector_watchdog"

    def __init__(
        self,
        interval_seconds: int = 60,
        shutdown_event: asyncio.Event | None = None,
    ) -> None:
        super().__init__(interval_seconds)
        self._entries: list[_ConnectorState] = []
        self._shutdown_event = shutdown_event

    def register(
        self,
        connector: Any,
        label: str,
        queue: asyncio.Queue[dict[str, Any]],
        on_start: OnStartCallback | None = None,
    ) -> None:
        """Add a connector to watch.

        on_start: async callable(connector) run after every successful restart
        to re-apply dependency injection (set_* calls, engine wiring, etc.).
        """
        self._entries.append(
            _ConnectorState(
                connector=connector,
                label=label,
                queue=queue,
                on_start=on_start,
            )
        )

    def _is_shutting_down(self) -> bool:
        return self._shutdown_event is not None and self._shutdown_event.is_set()

    def _record_attempt(self, state: _ConnectorState) -> None:
        """Record a restart attempt timestamp and prune old entries."""
        now = time.monotonic()
        state.attempts.append(now)
        cutoff = now - _CB_WINDOW_SECONDS
        while state.attempts and state.attempts[0] < cutoff:
            state.attempts.popleft()

    def _circuit_open(self, state: _ConnectorState) -> bool:
        """Return True if circuit is open and cooldown has NOT expired."""
        if state.circuit_open_until is None:
            return False
        if time.monotonic() < state.circuit_open_until:
            return True
        # Cooldown expired — allow a single probe attempt but keep state until
        # the probe succeeds (reset happens in run_once on successful health check).
        return False

    def _maybe_open_circuit(self, state: _ConnectorState, exc: Exception) -> bool:
        """Open circuit if attempt threshold exceeded. Returns True if opened."""
        if len(state.attempts) >= _CB_MAX_ATTEMPTS:
            state.circuit_open_until = time.monotonic() + _CB_COOLDOWN_SECONDS
            logger.error(
                "watchdog.circuit_open",
                connector=state.label,
                reason=sanitize_exc(exc),
                cooldown_seconds=_CB_COOLDOWN_SECONDS,
            )
            return True
        return False

    async def run_once(self) -> None:
        for state in self._entries:
            if self._is_shutting_down():
                return

            # --- Health check ---
            try:
                healthy = await state.connector.is_healthy()
            except Exception as exc:
                logger.warning(
                    "watchdog.healthcheck_error",
                    connector=state.label,
                    error=repr(exc),
                )
                healthy = False

            # Re-check shutdown after the awaited health call — shutdown may
            # have fired while is_healthy() was blocked (e.g. network timeout).
            if self._is_shutting_down():
                return

            if healthy:
                # Reset circuit counters on confirmed healthy
                if state.attempts or state.circuit_open_until is not None:
                    state.attempts.clear()
                    state.circuit_open_until = None
                continue

            logger.warning("watchdog.connector_unhealthy", connector=state.label)

            # --- Circuit breaker guard ---
            if self._circuit_open(state):
                logger.debug(
                    "watchdog.circuit_skip",
                    connector=state.label,
                    open_until=state.circuit_open_until,
                )
                continue

            if self._is_shutting_down():
                return

            # --- Restart via BaseConnector.restart() (lifecycle-locked stop+start) ---
            self._record_attempt(state)
            last_exc: Exception | None = None
            for i, delay in enumerate(_RETRY_DELAYS, start=1):
                if self._is_shutting_down():
                    return
                await asyncio.sleep(delay)
                if self._is_shutting_down():
                    return
                try:
                    await state.connector.restart(state.queue)
                    logger.info(
                        "watchdog.restart_ok", connector=state.label, attempt=i
                    )
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.warning(
                        "watchdog.restart_attempt_failed",
                        connector=state.label,
                        attempt=i,
                        error=sanitize_exc(exc),
                    )

            if last_exc is not None:
                logger.error(
                    "watchdog.restart_failed",
                    connector=state.label,
                    error_type=type(last_exc).__name__,
                )
                self._maybe_open_circuit(state, last_exc)
                continue

            # --- Re-wire dependencies after successful restart ---
            if state.on_start is not None:
                try:
                    await state.on_start(state.connector)
                except Exception as exc:
                    logger.error(
                        "watchdog.rewire_failed",
                        connector=state.label,
                        error=sanitize_exc(exc),
                    )
