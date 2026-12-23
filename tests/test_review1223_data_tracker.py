"""Memory passes are neither starved by chatting nor blocked by a batch that always fails."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.memory.services import message_tracker
from cogs.memory.services.message_tracker import MessageTracker


class _Channel(discord.TextChannel):
    """A channel holding messages 1 to ``count``."""

    def __init__(self, channel_id, count=0):
        self.id = channel_id
        self.count = count

    async def fetch_message(self, message_id):
        if not 1 <= message_id <= self.count:
            raise discord.NotFound(SimpleNamespace(status=404, reason=""), "gone")
        return SimpleNamespace(id=message_id, created_at=message_id)

    async def history(
        self, after: discord.Object | int, limit: int, oldest_first: bool = True
    ) -> AsyncIterator[SimpleNamespace]:
        """Yield messages following the exact Discord snowflake cursor."""
        cursor = after.id if isinstance(after, discord.Object) else after
        for message_id in range(cursor + 1, min(cursor + limit, self.count) + 1):
            yield SimpleNamespace(id=message_id, created_at=message_id)


class _Storage:
    def __init__(self, start=1):
        self.start = start

    async def get_channel_memory_state(self, channel_id):
        return {"start_message_id": self.start, "message_count": 5, "last_summary_text": ""}

    async def update_channel_memory_state(self, channel_id, message_count, start_message_id, **_):
        self.start = start_message_id


def _tracker(delay=0.03):
    settings = SimpleNamespace(processing_delay=delay, processing_concurrency=1, message_threshold=8)
    return MessageTracker(bot=None, storage=_Storage(), settings=settings)


@pytest.mark.asyncio
async def test_chats_elsewhere_do_not_restart_a_waiting_pass():
    tracker, runs = _tracker(), []
    tracker._process_channel_memory = AsyncMock(side_effect=lambda channel: runs.append(channel.id))
    tracker._schedule_processing(_Channel(1))
    for _ in range(10):
        await asyncio.sleep(0.01)
        tracker.interrupt_all()
    assert runs == [1]


@pytest.mark.asyncio
async def test_a_channel_that_is_never_quiet_is_still_processed():
    tracker, runs = _tracker(), []
    tracker._process_channel_memory = AsyncMock(side_effect=lambda channel: runs.append(channel.id))
    for _ in range(25):
        tracker._schedule_processing(_Channel(1))
        await asyncio.sleep(0.01)
    assert runs


@pytest.fixture
def poisoned(monkeypatch):
    """Summarizing fails for every batch that holds message 6."""
    batches = []

    async def summarize(messages, previous_summary=""):
        batches.append([m.id for m in messages])
        return None if state["fails"](batches[-1]) else []

    state = {"fails": lambda ids: 6 in ids, "batches": batches}
    monkeypatch.setattr(message_tracker, "EventSummarizationService", lambda *_: SimpleNamespace(summarize_events=summarize))
    monkeypatch.setattr(message_tracker.discord.utils, "snowflake_time", lambda i: i - 1)
    monkeypatch.setattr(message_tracker.func, "report_error", AsyncMock())
    return state


@pytest.mark.asyncio
async def test_a_failed_pass_is_not_repeated_by_the_next_messages(poisoned):
    tracker, channel = _tracker(delay=0), _Channel(1, 20)
    for _ in range(10):
        tracker._schedule_processing(channel)
        await asyncio.sleep(0.01)
    assert len(poisoned["batches"]) == 1 and tracker.storage.start == 1


async def _passes(tracker, channel, count):
    for _ in range(count):
        await tracker._process_channel_memory(channel)
        for task in tracker._processing_tasks.values():
            task.cancel()


@pytest.mark.asyncio
async def test_one_bad_message_is_isolated_and_only_it_is_skipped(poisoned):
    tracker, channel = _tracker(delay=60), _Channel(1, 20)
    for _ in range(20):
        await _passes(tracker, channel, 1)
        tracker._record_success(2, 16)  # another channel is summarized meanwhile
    assert tracker.storage.start == 20
    done = [ids for ids in poisoned["batches"] if 6 not in ids]
    assert {i for ids in done for i in ids} == set(range(1, 21)) - {6}


@pytest.mark.asyncio
async def test_a_model_outage_skips_nothing(poisoned):
    tracker, channel = _tracker(delay=60), _Channel(1, 20)
    poisoned["fails"] = lambda ids: True
    await _passes(tracker, channel, 15)
    assert tracker.storage.start == 1
    poisoned["fails"] = lambda ids: False
    await _passes(tracker, channel, 10)
    assert tracker.storage.start == 20 and not tracker._batch_limits


class _SnowflakeChannel(discord.TextChannel):
    """A channel with messages sharing a timestamp but having distinct snowflakes."""

    def __init__(self, channel_id: int, message_ids: list[int]) -> None:
        self.id = channel_id
        self.message_ids = message_ids

    async def fetch_message(self, message_id: int) -> SimpleNamespace:
        """Fetch a message by its exact snowflake."""
        if message_id not in self.message_ids:
            raise discord.NotFound(SimpleNamespace(status=404, reason=""), "gone")
        return SimpleNamespace(id=message_id, created_at=discord.utils.snowflake_time(message_id))

    async def history(
        self, after: discord.Object | datetime, limit: int, oldest_first: bool = True
    ) -> AsyncIterator[SimpleNamespace]:
        """Return messages after the same cursor used by the Discord API."""
        cursor = discord.utils.time_snowflake(after, high=True) if isinstance(after, datetime) else after.id
        ids = [message_id for message_id in self.message_ids if message_id > cursor]
        for message_id in ids[:limit]:
            yield await self.fetch_message(message_id)


@pytest.mark.asyncio
async def test_a_bad_first_message_does_not_skip_healthy_snowflakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolation must include the first message and use IDs rather than rounded timestamps."""
    base = 123456789 << 22
    ids = [base + 10, base + 20, base + 30, base + (1 << 22) + 10]
    channel = _SnowflakeChannel(1, ids)
    tracker = _tracker(delay=60)
    tracker.storage.start = ids[0]
    processed: set[int] = set()

    async def summarize(messages: list[SimpleNamespace], previous_summary: str = "") -> list | None:
        batch = {message.id for message in messages}
        if ids[0] in batch:
            return None
        processed.update(batch)
        return []

    monkeypatch.setattr(
        message_tracker, "EventSummarizationService",
        lambda *_: SimpleNamespace(summarize_events=summarize),
    )
    for _ in range(20):
        await _passes(tracker, channel, 1)
        tracker._record_success(2, 16)
    assert processed == set(ids[1:])
    assert tracker.storage.start == ids[-1]
