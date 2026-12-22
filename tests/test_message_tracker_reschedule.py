"""A message arriving while a channel summary runs must not cancel that summary."""
import asyncio
import sys
from types import SimpleNamespace

import discord
import pytest

from cogs.memory.services.message_tracker import MessageTracker


class _Channel(discord.TextChannel):
    def __init__(self, channel_id):
        self.id = channel_id


def _tracker(delay=0.01):
    settings = SimpleNamespace(processing_delay=delay, processing_concurrency=1)
    return MessageTracker(bot=None, storage=None, settings=settings)


@pytest.mark.asyncio
async def test_new_message_does_not_cancel_a_running_pass():
    tracker = _tracker()
    started, release, finished = asyncio.Event(), asyncio.Event(), []

    async def fake_process(channel):
        started.set()
        await release.wait()
        finished.append(channel.id)

    tracker._process_channel_memory = fake_process
    channel = _Channel(1)

    tracker._schedule_processing(channel)
    await asyncio.wait_for(started.wait(), 1)
    # Messages keep arriving in the busy channel while the LLM works.
    for _ in range(3):
        tracker._schedule_processing(channel)
    release.set()
    await asyncio.wait_for(tracker._processing_tasks[1], 1)

    assert finished == [1]
    assert 1 not in tracker._running_channels


@pytest.mark.asyncio
async def test_new_message_still_debounces_a_waiting_pass():
    tracker = _tracker(delay=0.05)
    calls = []

    async def fake_process(channel):
        calls.append(channel.id)

    tracker._process_channel_memory = fake_process
    channel = _Channel(2)

    tracker._schedule_processing(channel)
    first = tracker._processing_tasks[2]
    tracker._schedule_processing(channel)
    await asyncio.wait_for(tracker._processing_tasks[2], 1)
    await asyncio.sleep(0)

    assert first.cancelled() or first.done()
    assert calls == [2]


@pytest.mark.asyncio
async def test_interrupt_all_still_stops_a_running_pass():
    tracker = _tracker()
    started = asyncio.Event()
    state = {}

    async def fake_process(channel):
        tracker._active_summarization_task = asyncio.current_task()
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            state["interrupted"] = True

    tracker._process_channel_memory = fake_process
    channel = _Channel(3)
    tracker._schedule_processing(channel)
    task = tracker._processing_tasks[3]
    await asyncio.wait_for(started.wait(), 1)

    tracker.interrupt_all()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)

    assert state == {"interrupted": True}
    assert 3 not in tracker._running_channels


@pytest.mark.asyncio
async def test_an_interrupted_pass_is_queued_again_until_the_limit():
    tracker = _tracker()
    runs, finished = [], []
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_process(channel):
        runs.append(channel.id)
        started.set()
        await release.wait()
        finished.append(channel.id)

    tracker._process_channel_memory = fake_process
    tracker._schedule_processing(_Channel(4))
    for _ in range(tracker.MAX_INTERRUPTS):
        await asyncio.wait_for(started.wait(), 1)
        started.clear()
        tracker.interrupt_all()
    await asyncio.wait_for(started.wait(), 1)
    tracker.interrupt_all()  # over the limit: left to finish
    release.set()
    await asyncio.wait_for(tracker._processing_tasks[4], 1)

    assert len(runs) == tracker.MAX_INTERRUPTS + 1 and finished == [4]


class _Storage:
    def __init__(self):
        self.updates = []

    async def get_channel_memory_state(self, channel_id):
        return {"start_message_id": 10, "message_count": 5, "last_summary_text": "old"}

    async def update_channel_memory_state(self, **state):
        self.updates.append(state)


def _history_channel():
    channel = _Channel(5)
    message = SimpleNamespace(id=11, created_at=discord.utils.utcnow())

    async def fetch_message(message_id):
        return message

    async def history(**kwargs):
        return
        yield

    channel.fetch_message = fetch_message
    channel.history = history
    return channel


def _summarizer(monkeypatch, result):
    async def summarize_events(self, messages, previous_summary=""):
        return result

    module = sys.modules[MessageTracker.__module__]
    monkeypatch.setattr(module.EventSummarizationService, "__init__", lambda self, *a: None)
    monkeypatch.setattr(module.EventSummarizationService, "summarize_events", summarize_events)


@pytest.mark.asyncio
@pytest.mark.parametrize("result, advances", [([], 1), (None, 0)])
async def test_only_a_successful_empty_summary_advances(monkeypatch, result, advances):
    tracker = _tracker()
    tracker.storage = _Storage()
    _summarizer(monkeypatch, result)

    await tracker._process_channel_memory(_history_channel())

    assert len(tracker.storage.updates) == advances
    assert not tracker._committing


@pytest.mark.asyncio
async def test_interrupt_does_not_stop_a_pass_that_is_writing(monkeypatch):
    tracker = _tracker()
    tracker.storage = _Storage()
    writing, release = asyncio.Event(), asyncio.Event()

    async def process_event_summaries(self, summaries):
        writing.set()
        await release.wait()

    module = sys.modules[MessageTracker.__module__]
    monkeypatch.setattr(module.VectorizationService, "process_event_summaries", process_event_summaries)
    _summarizer(monkeypatch, [SimpleNamespace(query_value="new")])

    tracker._schedule_processing(_history_channel())
    task = tracker._processing_tasks[5]
    await asyncio.wait_for(writing.wait(), 1)
    tracker.interrupt_all()
    release.set()
    await asyncio.wait_for(task, 1)

    assert [u["start_message_id"] for u in tracker.storage.updates] == [11]
    assert tracker._processing_tasks[5] is task
