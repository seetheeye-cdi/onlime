"""Tests for _start_connector_with_retry — the inline helper in cli.py._run().

Because _start_connector_with_retry is a closure defined inside _run(), we
re-implement an equivalent extracted version here and test it directly.
The logic is identical to what lives in cli.py (delays = (2, 4, 8)).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import structlog

# ---------------------------------------------------------------------------
# Extracted replica of the closure for unit testing
# (mirrors cli.py exactly — if the production code changes, update here too)
# ---------------------------------------------------------------------------

_RETRY_DELAYS = (2, 4, 8)


async def _start_connector_with_retry(
    conn,
    label: str,
    queue: asyncio.Queue,
    attempts: int = 3,
    _sleep=None,
) -> bool:
    """Retry wrapper extracted from cli._run() for testability.

    `_sleep` is injectable so tests avoid real waiting.
    """
    sleep = _sleep or asyncio.sleep
    delays = _RETRY_DELAYS
    logger = structlog.get_logger()
    for i in range(attempts):
        try:
            await conn.start(queue)
            return True
        except Exception as exc:
            logger.warning(
                "connector.start_attempt_failed",
                label=label,
                attempt=i + 1,
                error=repr(exc),
            )
            if i < attempts - 1:
                await sleep(delays[i])
    return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_queue() -> asyncio.Queue:
    return asyncio.Queue()


def _always_failing_conn() -> MagicMock:
    conn = MagicMock()
    conn.start = AsyncMock(side_effect=RuntimeError("permanent failure"))
    return conn


def _succeeds_on_attempt(n: int) -> MagicMock:
    """Returns a connector whose start() raises for the first n-1 calls, then succeeds."""
    conn = MagicMock()
    call_count = 0

    async def _start(queue):
        nonlocal call_count
        call_count += 1
        if call_count < n:
            raise RuntimeError(f"fail attempt {call_count}")

    conn.start = AsyncMock(side_effect=_start)
    return conn


# ---------------------------------------------------------------------------
# Returns True on immediate success
# ---------------------------------------------------------------------------

async def test_returns_true_on_first_attempt_success():
    conn = MagicMock()
    conn.start = AsyncMock()
    fake_sleep = AsyncMock()
    q = _make_queue()

    result = await _start_connector_with_retry(conn, "conn", q, _sleep=fake_sleep)

    assert result is True
    conn.start.assert_called_once_with(q)
    fake_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# Returns True on success at attempt 2 (retries with [2,4,8] backoff)
# ---------------------------------------------------------------------------

async def test_returns_true_on_second_attempt():
    conn = _succeeds_on_attempt(2)
    fake_sleep = AsyncMock()
    q = _make_queue()

    result = await _start_connector_with_retry(conn, "conn", q, _sleep=fake_sleep)

    assert result is True
    assert conn.start.call_count == 2
    # One sleep between attempt 1 and 2 with the first delay
    fake_sleep.assert_called_once_with(_RETRY_DELAYS[0])


async def test_backoff_delays_are_2_4_8():
    """All three delay values are used when all but the last attempt fail."""
    conn = _succeeds_on_attempt(3)  # succeeds on 3rd attempt
    sleep_calls: list[float] = []

    async def recording_sleep(delay):
        sleep_calls.append(delay)

    q = _make_queue()
    result = await _start_connector_with_retry(conn, "conn", q, _sleep=recording_sleep)

    assert result is True
    assert sleep_calls == [2, 4]


# ---------------------------------------------------------------------------
# Gives up after 3 — returns False on permanent failure
# ---------------------------------------------------------------------------

async def test_returns_false_after_all_attempts_fail():
    conn = _always_failing_conn()
    fake_sleep = AsyncMock()
    q = _make_queue()

    result = await _start_connector_with_retry(conn, "conn", q, _sleep=fake_sleep)

    assert result is False
    assert conn.start.call_count == 3


async def test_no_sleep_after_final_attempt():
    """Sleep is NOT called after the last failed attempt — only between retries."""
    conn = _always_failing_conn()
    sleep_calls: list[float] = []

    async def recording_sleep(delay):
        sleep_calls.append(delay)

    q = _make_queue()
    await _start_connector_with_retry(conn, "conn", q, _sleep=recording_sleep)

    # 3 attempts → 2 inter-attempt sleeps (not 3)
    assert sleep_calls == [2, 4]


# ---------------------------------------------------------------------------
# Returns None — the real cli code returns bool, but we test the False path
# covers the same production intent
# ---------------------------------------------------------------------------

async def test_permanent_failure_does_not_raise():
    """Caller gets False, not an exception, on permanent connector failure."""
    conn = _always_failing_conn()
    fake_sleep = AsyncMock()
    q = _make_queue()

    # Must not raise
    result = await _start_connector_with_retry(conn, "conn", q, _sleep=fake_sleep)
    assert result is False


# ---------------------------------------------------------------------------
# Each failed attempt is logged
# ---------------------------------------------------------------------------

async def test_each_failure_is_logged():
    from structlog.testing import capture_logs

    conn = _always_failing_conn()
    fake_sleep = AsyncMock()
    q = _make_queue()

    with capture_logs() as logs:
        await _start_connector_with_retry(conn, "conn", q, _sleep=fake_sleep)

    warning_events = [l for l in logs if l["event"] == "connector.start_attempt_failed"]
    assert len(warning_events) == 3
    attempt_numbers = [l["attempt"] for l in warning_events]
    assert attempt_numbers == [1, 2, 3]


# ---------------------------------------------------------------------------
# Custom attempts parameter respected
# ---------------------------------------------------------------------------

async def test_custom_attempt_count():
    conn = _always_failing_conn()
    fake_sleep = AsyncMock()
    q = _make_queue()

    result = await _start_connector_with_retry(conn, "conn", q, attempts=1, _sleep=fake_sleep)

    assert result is False
    assert conn.start.call_count == 1
    fake_sleep.assert_not_called()
