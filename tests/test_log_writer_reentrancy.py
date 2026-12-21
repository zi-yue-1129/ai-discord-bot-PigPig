"""Logging from a garbage-collection callback must not deadlock the background log writer.

Garbage collection can run at any bytecode, including inside the log worker's queue call. A
finalizer that logs (for example a Gemini client's ``__del__``) then calls ``enqueue`` on the
same thread while the queue's internal lock is already held. A lock-based queue waits for itself
forever, and every later log call blocks, which froze the whole bot.
"""

from __future__ import annotations

import threading

import pytest

from addons.logging import BackgroundWriter

JOIN_TIMEOUT_SECONDS = 3.0


@pytest.fixture
def writer() -> BackgroundWriter:
    """Create a private writer so the process-wide singleton is untouched."""
    instance = BackgroundWriter()
    yield instance
    instance.stop(timeout=JOIN_TIMEOUT_SECONDS)


def _enqueue_in_thread(writer: BackgroundWriter) -> threading.Thread:
    """Run one ``enqueue`` on a helper thread so a deadlock cannot hang the test run."""
    thread = threading.Thread(
        target=writer.enqueue, args=("Bot", "DEBUG", '{"message":"from a finalizer"}', "2026-12-21T00:00:00Z"), daemon=True
    )
    thread.start()
    thread.join(timeout=JOIN_TIMEOUT_SECONDS)
    return thread


def test_enqueue_does_not_wait_on_the_queue_internal_lock(writer: BackgroundWriter) -> None:
    # A lock-based Queue exposes its internal lock as ``mutex``; holding it models the worker being
    # inside ``get`` when garbage collection runs a logging finalizer. A queue without a Python-level
    # lock has nothing to hold, so the placeholder lock below changes nothing for it.
    internal_lock = getattr(writer._queue, "mutex", threading.Lock())

    with internal_lock:
        thread = _enqueue_in_thread(writer)
        still_blocked = thread.is_alive()
    thread.join(timeout=JOIN_TIMEOUT_SECONDS)

    assert not still_blocked, "enqueue blocked while the queue's internal lock was held (GC re-entrancy deadlock)"


def test_a_full_queue_drops_records_instead_of_blocking(writer: BackgroundWriter) -> None:
    writer._stop_event.set()
    writer._thread.join(timeout=JOIN_TIMEOUT_SECONDS)
    for _ in range(writer.queue_maxsize + 5):
        writer.enqueue("Bot", "DEBUG", '{"message":"x"}', "2026-12-21T00:00:00Z")

    assert writer._metrics["dropped"] >= 5
    assert writer._metrics["emitted"] <= writer.queue_maxsize
