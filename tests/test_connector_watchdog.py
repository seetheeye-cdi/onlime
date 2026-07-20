"""Tests for ConnectorWatchdog — health polling, restart, circuit breaker."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from onlime.maintenance.connector_watchdog import (
    ConnectorWatchdog,
    _CB_COOLDOWN_SECONDS,
    _CB_MAX_ATTEMPTS,
    _CB_WINDOW_SECONDS,
)


def _make_queue() -> asyncio.Queue[dict]:
    return asyncio.Queue()


def _healthy_connector() -> MagicMock:
    conn = MagicMock()
    conn.is_healthy = AsyncMock(return_value=True)
    conn.restart = AsyncMock()
    return conn


def _dead_connector() -> MagicMock:
    conn = MagicMock()
    conn.is_healthy = AsyncMock(return_value=False)
    conn.restart = AsyncMock()
    return conn


# ---------------------------------------------------------------------------
# all-healthy-no-restart
# ---------------------------------------------------------------------------

async def test_healthy_connector_is_not_restarted(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _healthy_connector()
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "test-conn", q)

    await watchdog.run_once()

    conn.restart.assert_not_called()


# ---------------------------------------------------------------------------
# dead-connector-restarted
# ---------------------------------------------------------------------------

async def test_dead_connector_triggers_restart(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "dead-conn", q)

    await watchdog.run_once()

    conn.restart.assert_called_once_with(q)


async def test_restart_logged_on_success(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "dead-conn", q)

    with capture_logs() as logs:
        await watchdog.run_once()

    events = [l["event"] for l in logs]
    assert "watchdog.restart_ok" in events


# ---------------------------------------------------------------------------
# restart-failure-logs
# ---------------------------------------------------------------------------

async def test_restart_failure_is_logged(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    conn.restart = AsyncMock(side_effect=RuntimeError("boom"))
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "flaky-conn", q)

    with capture_logs() as logs:
        await watchdog.run_once()

    events = [l["event"] for l in logs]
    assert "watchdog.restart_failed" in events


async def test_restart_retried_three_times_on_failure(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    conn.restart = AsyncMock(side_effect=RuntimeError("always fails"))
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "flaky-conn", q)

    await watchdog.run_once()

    # _RETRY_DELAYS has 3 elements → 3 attempts
    assert conn.restart.call_count == 3


# ---------------------------------------------------------------------------
# on_start-callback-invoked
# ---------------------------------------------------------------------------

async def test_on_start_callback_called_after_successful_restart(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    on_start_calls: list = []

    async def on_start(c):
        on_start_calls.append(c)

    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q, on_start=on_start)

    await watchdog.run_once()

    assert on_start_calls == [conn]


async def test_on_start_callback_not_called_when_restart_fails(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    conn.restart = AsyncMock(side_effect=RuntimeError("fail"))
    on_start_calls: list = []

    async def on_start(c):
        on_start_calls.append(c)

    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q, on_start=on_start)

    await watchdog.run_once()

    assert on_start_calls == []


# ---------------------------------------------------------------------------
# circuit-breaker-opens-after-5
# ---------------------------------------------------------------------------

async def test_circuit_opens_after_max_attempts(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    conn.restart = AsyncMock(side_effect=RuntimeError("fail"))
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    state = watchdog._entries[0]

    # Inject enough prior attempt timestamps to exceed _CB_MAX_ATTEMPTS (5)
    now = time.monotonic()
    for _ in range(_CB_MAX_ATTEMPTS):
        state.attempts.append(now)

    with capture_logs() as logs:
        await watchdog.run_once()

    events = [l["event"] for l in logs]
    assert "watchdog.circuit_open" in events
    assert state.circuit_open_until is not None


# ---------------------------------------------------------------------------
# circuit-breaker-cooldown — circuit open skips restart
# ---------------------------------------------------------------------------

async def test_circuit_open_skips_restart(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    state = watchdog._entries[0]
    # Force circuit open into the future
    state.circuit_open_until = time.monotonic() + _CB_COOLDOWN_SECONDS

    with capture_logs() as logs:
        await watchdog.run_once()

    conn.restart.assert_not_called()
    events = [l["event"] for l in logs]
    assert "watchdog.circuit_skip" in events


async def test_circuit_resets_after_cooldown_expires_and_connector_heals(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _healthy_connector()
    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    state = watchdog._entries[0]
    # Expired cooldown
    state.circuit_open_until = time.monotonic() - 1
    state.attempts.append(time.monotonic())

    await watchdog.run_once()

    # Healthy connector clears circuit state
    assert state.circuit_open_until is None
    assert len(state.attempts) == 0


# ---------------------------------------------------------------------------
# shutdown-event-skips-restart
# ---------------------------------------------------------------------------

async def test_shutdown_event_prevents_restart(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = _dead_connector()
    shutdown = asyncio.Event()
    shutdown.set()

    watchdog = ConnectorWatchdog(interval_seconds=60, shutdown_event=shutdown)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    await watchdog.run_once()

    conn.restart.assert_not_called()


async def test_shutdown_event_stops_mid_retry_loop(monkeypatch):
    """Shutdown set while inside the retry delay loop aborts remaining attempts."""
    shutdown = asyncio.Event()
    sleep_call_count = 0

    async def fake_sleep(delay):
        nonlocal sleep_call_count
        sleep_call_count += 1
        # Set shutdown on the first sleep so subsequent iterations bail out
        shutdown.set()

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    conn = _dead_connector()
    conn.restart = AsyncMock(side_effect=RuntimeError("fail"))
    watchdog = ConnectorWatchdog(interval_seconds=60, shutdown_event=shutdown)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    await watchdog.run_once()

    # Only one sleep + one attempt before shutdown guard fires
    assert conn.restart.call_count <= 1


# ---------------------------------------------------------------------------
# healthcheck exception treated as unhealthy
# ---------------------------------------------------------------------------

async def test_healthcheck_exception_treated_as_unhealthy(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    conn = MagicMock()
    conn.is_healthy = AsyncMock(side_effect=Exception("network gone"))
    conn.restart = AsyncMock()

    watchdog = ConnectorWatchdog(interval_seconds=60)
    q = _make_queue()
    watchdog.register(conn, "conn", q)

    with capture_logs() as logs:
        await watchdog.run_once()

    events = [l["event"] for l in logs]
    assert "watchdog.healthcheck_error" in events
    conn.restart.assert_called()
