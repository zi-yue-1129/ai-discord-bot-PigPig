"""Making an event answers Discord first, reads the opt-out list off the event loop, and then
decides again whether the event may still be made (#384)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, List, Optional

import discord
import pytest

from cogs.events import MAX_UPCOMING_PER_USER, EventsCog
from cogs.events_lib.store import EventStore

GUILD_ID, CHANNEL_ID, HOST_ID, MESSAGE_ID = 42, 500, 1, 900
NOW = 1_800_000_000.0


class World:
    """An events cog whose opt-out read runs ``during_read`` while it is waiting."""

    def __init__(self, path: Path) -> None:
        self.log: List[Any] = []
        self.can_post = True
        self.hidden: Optional[set] = set()
        self.reading, self.may_finish = threading.Event(), threading.Event()
        self.may_finish.set()
        self.store = EventStore(path)
        self.cog = EventsCog(SimpleNamespace(get_cog=lambda name: None, get_channel=lambda channel_id: None), store=self.store)
        self.cog._now = lambda: NOW
        self.cog.parse_time = lambda text, guild_id=None: SimpleNamespace(timestamp=lambda: NOW + float(text))
        self.cog.hidden_ids = self._read
        host = SimpleNamespace(id=HOST_ID)
        self.guild = SimpleNamespace(id=GUILD_ID, get_member=lambda user_id: host)
        self.channel = SimpleNamespace(
            id=CHANNEL_ID, guild=self.guild, type=discord.ChannelType.text, permissions_for=self._permissions, send=self._send
        )

    def _permissions(self, member: Any) -> Any:
        return SimpleNamespace(
            view_channel=True, read_message_history=True, send_messages=self.can_post, use_application_commands=True
        )

    def _read(self, guild_id: int) -> Optional[set]:
        self.log.append(("read", threading.current_thread() is threading.main_thread()))
        self.reading.set()
        assert self.may_finish.wait(5)
        return self.hidden

    async def _send(self, content: Any = None, **kwargs: Any) -> Any:
        self.view = kwargs["view"]
        return self.message()

    def message(self) -> Any:
        async def edit(**kwargs: Any) -> None:
            self.log.append(("message edit", kwargs))

        return SimpleNamespace(id=MESSAGE_ID, edit=edit)

    def interaction(self) -> Any:
        def record(name: str) -> Callable[..., Awaitable[Any]]:
            async def call(*args: Any, **kwargs: Any) -> Any:
                self.log.append((name, args[0] if args else kwargs))
                return self.message()

            return call

        return SimpleNamespace(
            guild=self.guild, guild_id=GUILD_ID, channel=self.channel, channel_id=CHANNEL_ID, message=self.message(),
            user=SimpleNamespace(id=HOST_ID),
            response=SimpleNamespace(defer=record("defer"), send_message=record("send"), edit_message=record("respond")),
            followup=SimpleNamespace(send=record("followup")),
            edit_original_response=record("edit"), delete_original_response=record("delete"),
        )

    async def start(self, way: str) -> None:
        if way == "draft":
            await self.cog.post_draft(self.channel, SimpleNamespace(id=HOST_ID), "raid", "3600")
            await self.cog.confirm_draft(self.interaction(), self.view)
        elif way == "together":
            await self.cog.create_for_member(self.interaction(), "raid", "3600")
        else:
            await EventsCog.create.callback(self.cog, self.interaction(), "raid", "3600", 0, 15)

    async def start_and_change(self, way: str, change: Callable[[], Any]) -> None:
        """Runs ``change`` on the event loop while the opt-out list is being read."""
        self.may_finish.clear()
        task = asyncio.create_task(self.start(way))
        try:
            assert await asyncio.to_thread(self.reading.wait, 5)
            result = change()
            if asyncio.iscoroutine(result):
                await result
        finally:
            self.may_finish.set()
        await task

    def made(self) -> int:
        return self.store.count_upcoming(GUILD_ID, NOW)

    def told(self) -> Any:
        """What the host was told: the last text, on the draft or as an answer."""
        name, value = self.log[-1]
        return value["content"] if isinstance(value, dict) else value


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "events.db")


WAYS = pytest.mark.parametrize("way", ["draft", "command", "together"])


@WAYS
@pytest.mark.asyncio
async def test_discord_is_answered_before_the_opt_out_list_is_read_on_a_worker_thread(world: World, way: str) -> None:
    await world.start(way)
    assert [name for name, _ in world.log] == ["defer", "read", "edit"]
    assert world.log[1] == ("read", False)
    # A command or form gets a new public message; a draft is edited in place.
    assert world.log[0][1] == ({} if way == "draft" else {"thinking": True})
    assert world.store.by_message(MESSAGE_ID) is not None
    assert world.log[-1][1]["allowed_mentions"].everyone is False


@WAYS
@pytest.mark.asyncio
async def test_a_host_who_hides_while_the_list_is_read_is_not_named(world: World, way: str) -> None:
    await world.start_and_change(way, lambda: setattr(world, "hidden", {HOST_ID}))
    assert f"<@{HOST_ID}>" not in str(world.log[-1][1]["embed"].to_dict())


@WAYS
@pytest.mark.asyncio
async def test_nobody_is_named_while_the_list_cannot_be_read(world: World, way: str) -> None:
    world.hidden = None
    await world.start(way)
    assert world.made() == 1 and "<@" not in str(world.log[-1][1]["embed"].to_dict())


@WAYS
@pytest.mark.asyncio
async def test_no_event_is_made_by_a_cog_unloaded_meanwhile(world: World, way: str) -> None:
    await world.start_and_change(way, world.cog.cog_unload)
    assert world.made() == 0 and world.told() == "post_failed"


@pytest.mark.parametrize("way", ["draft", "together"])
@pytest.mark.asyncio
async def test_no_event_is_made_for_a_host_who_lost_the_channel_meanwhile(world: World, way: str) -> None:
    await world.start_and_change(way, lambda: setattr(world, "can_post", False))
    assert world.made() == 0 and world.told() == "cannot_post"


@WAYS
@pytest.mark.asyncio
async def test_the_limits_hold_for_events_made_meanwhile(world: World, way: str) -> None:
    def fill() -> None:
        for index in range(MAX_UPCOMING_PER_USER):
            world.store.add(GUILD_ID, CHANNEL_ID, HOST_ID, f"other {index}", NOW + 600, 0, 15, NOW)

    await world.start_and_change(way, fill)
    assert world.made() == MAX_UPCOMING_PER_USER and world.told() == "user_limit"
    if way != "draft":  # the public "thinking" message goes, only the host is told
        assert [name for name, _ in world.log][-2:] == ["delete", "followup"]


@WAYS
@pytest.mark.asyncio
async def test_a_cancel_while_the_event_is_posted_takes_it_back(world: World, way: str) -> None:
    posting = asyncio.Event()
    real = world.interaction

    def hanging() -> Any:
        interaction = real()

        async def edit(**kwargs: Any) -> None:
            posting.set()
            await asyncio.Event().wait()

        interaction.edit_original_response = edit
        return interaction

    world.interaction = hanging  # type: ignore[method-assign]
    task = asyncio.create_task(world.start(way))
    await asyncio.wait_for(posting.wait(), 5)
    assert world.made() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.made() == 0


@pytest.mark.asyncio
async def test_a_failure_after_the_event_is_up_leaves_its_message_alone(world: World) -> None:
    async def broken(event_id: int) -> None:
        raise RuntimeError("sync failed")

    world.cog.sync_native = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await world.start("draft")
    assert world.made() == 1 and not [name for name, _ in world.log if name == "message edit"]


@pytest.mark.asyncio
async def test_a_button_press_is_answered_before_the_event_is_looked_up(world: World) -> None:
    seen: List[bool] = []
    lookup = world.store.by_message

    def by_message(message_id: int) -> Any:
        seen.append(any(name == "defer" for name, _ in world.log))
        return lookup(message_id)

    world.store.by_message = by_message  # type: ignore[method-assign]
    await world.cog.answer(world.interaction(), None)
    assert seen and all(seen)
