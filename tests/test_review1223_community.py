"""Regression tests for the community findings of the 2026-12-23 review (events, quotes, recap)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

import cogs.events as events_module
from cogs.community_lib.dates import parse_timezone
from cogs.community_lib.recap import public_channel_ids
from cogs.community_lib.text import cut
from cogs.events import NATIVE_RETRY_SECONDS, EventsCog
from cogs.events_lib.store import GOING, NATIVE_REMOVED, REMINDED, EventStore
from cogs.quotes import QuotesCog
from test_events_wheel_story import GUILD_ID, NOW, FakeChannel, FakeInteraction, _event, _events_cog
from test_quotes import GUILD_ID as QUOTE_GUILD
from test_quotes import World


def _http_error(status: int = 503) -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"), "x")


@pytest.fixture
def store(tmp_path: Any) -> EventStore:
    return EventStore(tmp_path / "events.db")


@pytest.fixture
def world(tmp_path: Any) -> World:
    return World(tmp_path)


# --------------------------------------------------------------------- events


@pytest.mark.asyncio
async def test_reschedule_reads_the_time_on_the_servers_clock(store: EventStore) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    asked: List[Any] = []
    cog.parse_time = lambda text, guild_id=None: asked.append(guild_id)
    event = _event(store)
    interaction = FakeInteraction(event.creator_id)
    interaction.channel = channel

    await EventsCog.reschedule.callback(cog, interaction, event.id, "tomorrow 20:00")

    assert asked == [GUILD_ID]


def test_events_without_the_reminder_cog_use_taipei(store: EventStore) -> None:
    """Event time parsing is timezone-aware even without the reminder cog."""
    cog = _events_cog(store, FakeChannel())
    assert cog.parse_time("2026-12-23 08:00:00", GUILD_ID) == datetime(2026, 12, 23, 8, tzinfo=ZoneInfo("Asia/Taipei"))


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [aiohttp.ServerDisconnectedError(), ConnectionResetError(), asyncio.TimeoutError()])
async def test_a_network_drop_does_not_lose_the_reminder(store: EventStore, error: Exception) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event = _event(store, starts_in=60)
    store.sign_up(event.id, 2, GOING, NOW)
    send, calls = channel.send, []

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise error
        return await send(*args, **kwargs)

    channel.send = flaky
    await cog._deliver_due(NOW)
    assert store.reminded_users(event.id) == []
    await cog._deliver_due(NOW + 60)

    assert len(channel.sent) == 1 and "<@2>" in channel.sent[0][0]
    assert store.get(event.id).status == REMINDED


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden,expected", [({2}, [3]), ({2, 3}, []), (None, []), (sqlite3.OperationalError("locked"), [])])
async def test_event_reminder_respects_optouts(
    store: EventStore, hidden: set[int] | Exception | None, expected: list[int]
) -> None:
    """Even when no attendee can be mentioned, the event reminder is sent."""
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    def read_hidden(guild_id: int) -> set[int] | None:
        """Return the opt-outs or simulate a failed read."""
        if isinstance(hidden, Exception):
            raise hidden
        return hidden

    cog.hidden_ids = read_hidden
    event = _event(store, starts_in=60)
    for user_id in (2, 3):
        store.sign_up(event.id, user_id, GOING, NOW)

    await cog._deliver_due(NOW)

    assert len(channel.sent) == 1
    content, kwargs = channel.sent[0]
    assert [user.id for user in kwargs["allowed_mentions"].users] == expected
    for user_id in (2, 3):
        assert (f"<@{user_id}>" in content) == (user_id in expected)
    assert store.get(event.id).status == REMINDED


@pytest.mark.asyncio
async def test_a_network_drop_while_fetching_the_channel_is_retried(store: EventStore) -> None:
    cog = _events_cog(store, FakeChannel())
    event = _event(store, starts_in=60)
    store.sign_up(event.id, 2, GOING, NOW)

    async def fetch(_: int) -> Any:
        raise aiohttp.ServerDisconnectedError()

    cog.bot.get_channel, cog.bot.fetch_channel = lambda _: None, fetch
    await cog._deliver_due(NOW)

    assert store.get(event.id).attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden, expected", [({2, 3}, "going=1"), (None, "list_line_uncounted")])
async def test_the_event_list_does_not_count_hidden_members(store: EventStore, hidden: Any, expected: str) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event = _event(store)
    for user_id in (1, 2, 3):
        store.sign_up(event.id, user_id, GOING, NOW)
    cog.hidden_ids = lambda _: hidden
    interaction = FakeInteraction(5)
    interaction.channel = channel

    await EventsCog.list_events.callback(cog, interaction)

    assert expected in interaction.sent[0][0]


@pytest.mark.asyncio
async def test_the_event_list_waits_until_the_announcement_is_saved(store: EventStore) -> None:
    """Only announced events appear in the list, even though pending events reserve quota."""
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event_id = store.add(GUILD_ID, channel.id, 1, "Pending raid", NOW + 3600, 0, 15, NOW)
    store.sign_up(event_id, 1, GOING, NOW)
    interaction = FakeInteraction(5)
    interaction.channel = channel

    await EventsCog.list_events.callback(cog, interaction)

    assert interaction.sent[0][0] == "none_upcoming|"
    assert store.upcoming(GUILD_ID, NOW) == []
    assert store.count_upcoming(GUILD_ID, NOW) == 1
    store.set_message(event_id, 1234)
    await EventsCog.list_events.callback(cog, interaction)
    assert "Pending raid" in interaction.sent[1][0]
    assert "going=1" in interaction.sent[1][0]


@pytest.mark.asyncio
async def test_an_unannounced_event_cannot_be_joined_by_id(store: EventStore) -> None:
    """Direct sign-ups must wait until the event has an announcement."""
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    interaction = FakeInteraction(5)
    interaction.channel = channel
    interaction.guild.id = GUILD_ID
    event_id = store.add(GUILD_ID, channel.id, 1, "Pending raid", NOW + 3600, 0, 15, NOW)
    store.sign_up(event_id, 1, GOING, NOW)

    assert (await cog.answer_for_member(interaction.guild, 5, event_id, GOING))[0] == "not_found"
    assert store.roster(store.get(event_id)).going == [1]
    store.set_message(event_id, 1234)
    problem, _, roster = await cog.answer_for_member(interaction.guild, 5, event_id, GOING)
    assert problem is None and roster.going == [1, 5]


@pytest.mark.asyncio
async def test_an_unannounced_event_cannot_receive_a_signup_proposal(store: EventStore) -> None:
    """A guessed event ID cannot produce a confirmation question before announcement."""
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    interaction = FakeInteraction(5)
    interaction.channel = channel
    channel.guild = interaction.guild
    channel.guild.id = GUILD_ID
    event_id = store.add(GUILD_ID, channel.id, 1, "Pending raid", NOW + 3600, 0, 15, NOW)

    assert await cog.propose_answer(channel, interaction.user, event_id, GOING) == "not_found"
    assert channel.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_native_creation_recovers_after_the_id_write_fails(
    store: EventStore, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    """Recover the created Discord entry even if the bot reloads before retrying."""
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event = _event(store)
    entries: List[Any] = []
    create = AsyncMock()
    bot_user = SimpleNamespace(id=99)

    async def create_entry(**fields: Any) -> Any:
        """Record the scheduled event created on Discord."""
        entry = SimpleNamespace(
            id=777 + len(entries), creator_id=bot_user.id,
            description=fields["description"], edit=AsyncMock(), delete=AsyncMock(),
        )
        entries.append(entry)
        return entry

    create.side_effect = create_entry
    guild = SimpleNamespace(
        id=GUILD_ID, get_channel_or_thread=lambda _: channel,
        create_scheduled_event=create,
        fetch_scheduled_events=AsyncMock(side_effect=lambda: list(entries)),
        fetch_scheduled_event=AsyncMock(side_effect=lambda entry_id: next(e for e in entries if e.id == entry_id)),
    )
    cog.bot.user = bot_user
    cog.bot.get_guild = lambda _: guild
    cog._sync_enabled = lambda _: True
    monkeypatch.setattr(events_module, "is_public", lambda _: True)
    with closing(sqlite3.connect(store.path, timeout=10)) as connection:
        connection.execute(
            "CREATE TRIGGER fail_native_id BEFORE UPDATE OF discord_event_id ON events "
            "WHEN NEW.discord_event_id > 0 BEGIN SELECT RAISE(ABORT, 'write failed'); END"
        )
        connection.commit()
        first_result = (await asyncio.gather(cog.sync_native(event.id), return_exceptions=True))[0]
        assert create.await_count == 1
        connection.execute("DROP TRIGGER fail_native_id")
        connection.commit()

    if cancelled:
        store.cancel(event.id)
    reloaded = _events_cog(store, channel)
    reloaded.bot.user = bot_user
    reloaded.bot.get_guild = lambda _: guild
    reloaded._sync_enabled = lambda _: True
    await reloaded.sync_native(event.id)

    assert create.await_count == 1
    if cancelled:
        entries[0].delete.assert_awaited_once()
        assert store.get(event.id).discord_event_id is None
    else:
        assert store.get(event.id).discord_event_id == entries[0].id
    assert first_result is None


def test_the_uncounted_line_exists_in_every_language() -> None:
    root = Path(__file__).resolve().parent.parent / "translations"
    for language in ("zh_TW", "zh_CN", "ja_JP", "en_US"):
        responses = json.loads((root / language / "commands" / "events.json").read_text(encoding="utf-8"))["responses"]
        line = responses["list_line_uncounted"].format(id=1, title="t", when="w", link="l")
        assert "t" in line and "(l)" in line


@pytest.mark.asyncio
async def test_a_cancelled_event_is_taken_off_discords_list_after_a_failure(store: EventStore) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event = _event(store)
    store.set_discord_event(event.id, 777)
    failures: List[Exception] = [_http_error(), aiohttp.ServerDisconnectedError()]
    deleted: List[int] = []

    async def delete() -> None:
        if failures:
            raise failures.pop(0)
        deleted.append(777)

    async def fetch(_: int) -> Any:
        return SimpleNamespace(delete=delete)

    guild = SimpleNamespace(id=GUILD_ID, fetch_scheduled_event=fetch, get_channel_or_thread=lambda _: channel)
    cog.bot.get_guild = lambda _: guild
    store.cancel(event.id)
    await cog.sync_native(event.id)
    assert store.get(event.id).discord_event_id == 777

    await cog._retry_native_removals(NOW)
    await cog._retry_native_removals(NOW + 1)  # too soon
    assert deleted == []
    await cog._retry_native_removals(NOW + NATIVE_RETRY_SECONDS)

    assert deleted == [777] and store.get(event.id).discord_event_id is None


@pytest.mark.asyncio
async def test_an_entry_an_admin_removed_stays_removed(store: EventStore, monkeypatch: pytest.MonkeyPatch) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    event = _event(store)
    store.set_discord_event(event.id, 777)
    created: List[Any] = []

    async def fetch(_: int) -> Any:
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "x")

    async def create(**kwargs: Any) -> Any:
        created.append(kwargs)
        return SimpleNamespace(id=888)

    guild = SimpleNamespace(
        id=GUILD_ID, fetch_scheduled_event=fetch, create_scheduled_event=create, get_channel_or_thread=lambda _: channel
    )
    cog.bot.get_guild = lambda _: guild
    cog._sync_enabled = lambda _: True
    monkeypatch.setattr(events_module, "is_public", lambda _: True)
    for _ in range(3):
        await cog.sync_native(event.id)
    assert created == [] and store.get(event.id).discord_event_id == NATIVE_REMOVED

    store.cancel(event.id)
    assert store.cancelled_but_listed(NOW) == []


@pytest.mark.asyncio
async def test_opting_out_updates_the_messages_of_the_members_events(store: EventStore) -> None:
    channel = FakeChannel()
    cog = _events_cog(store, channel)
    joined, other = _event(store), _event(store)
    for event in (joined, other):
        store.sign_up(event.id, 2, GOING, NOW)
    store.sign_up(joined.id, 3, GOING, NOW)
    cog.hidden_ids = lambda _: {3}

    await cog.on_member_hidden(GUILD_ID, 3)

    assert "on_member_hidden" in [name for name, _ in cog.get_listeners()]
    assert len(channel.sent) == 1
    assert channel.sent[0][1]["embed"].fields[0].value == "<@2>"


# --------------------------------------------------------------------- quotes


POSTED = 500_000_000_000_000_000


async def _while_posting(world: World, during: Any) -> None:
    """Stars message ``POSTED`` and starts ``during`` while its hall post is being sent."""
    world.message(world.public, POSTED, 10, [11, 12])
    send, sending, go_on = world.hall.send, asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        sending.set()
        await go_on.wait()
        return await send(*args, **kwargs)

    world.hall.send = slow
    star = asyncio.create_task(world.star(world.public, POSTED))
    await sending.wait()
    other = asyncio.create_task(during())
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.gather(star, other)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["deleted", "opted out", "removed"])
async def test_a_quote_taken_down_while_it_is_posted_leaves_no_hall_post(world: World, how: str) -> None:
    async def during() -> None:
        if how == "deleted":
            await world.cog.on_raw_message_delete(SimpleNamespace(guild_id=QUOTE_GUILD, message_id=POSTED))
        elif how == "opted out":
            await world.cog.on_member_hidden(QUOTE_GUILD, 10)
        else:
            await QuotesCog.remove.callback(world.cog, _remover(world, 10), str(POSTED))

    await _while_posting(world, during)

    assert world.store.read_quotes(QUOTE_GUILD) == []
    assert world.hall.deleted == [9001]


def _remover(world: World, user_id: int) -> Any:
    replies: List[Any] = []

    async def defer(**_: Any) -> None:
        return None

    async def send(content: Any, **_: Any) -> None:
        replies.append(content)

    return SimpleNamespace(
        guild=world.guild, guild_id=QUOTE_GUILD, user=world.members[user_id], replies=replies,
        response=SimpleNamespace(defer=defer), followup=SimpleNamespace(send=send),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_http_error(), aiohttp.ServerDisconnectedError()])
async def test_a_hall_post_that_could_not_be_deleted_is_tried_again(world: World, error: Exception) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    partial = world.hall.get_partial_message

    async def refuse() -> None:
        raise error

    world.hall.get_partial_message = lambda _: SimpleNamespace(delete=refuse)
    await world.cog.on_member_hidden(QUOTE_GUILD, 10)
    assert world.store.read_quotes(QUOTE_GUILD) == []
    assert world.store.read_quote(500).hall_message_id == 9001

    world.hall.get_partial_message = partial
    await world.cog._retry_take_downs()
    assert world.hall.deleted == [9001] and world.store.read_quote(500) is None
    assert world.store.read_unfinished_take_downs() == []


@pytest.mark.asyncio
async def test_a_quote_taken_down_by_command_stays_on_record_after_the_retry(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    world.store.take_down_quote(500, forget=False)
    await world.cog._retry_take_downs()
    quote = world.store.read_quote(500)
    assert world.hall.deleted == [9001] and quote.removed and quote.hall_message_id is None


@pytest.mark.asyncio
async def test_a_quote_whose_hall_post_failed_is_posted_with_the_next_star(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    send = world.hall.send

    async def refuse(*_: Any, **__: Any) -> Any:
        raise _http_error(403)

    world.hall.send = refuse
    await world.star(world.public, 500)
    world.hall.send = send
    await world.star(world.public, 500)
    await world.star(world.public, 500)

    assert len(world.hall.sent) == 1
    assert world.store.read_quote(500).hall_message_id == 9001


@pytest.mark.asyncio
async def test_removing_with_a_number_too_large_for_an_id_answers(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    interaction = _remover(world, 10)
    await QuotesCog.remove.callback(world.cog, interaction, "9" * 20)
    assert interaction.replies == ["not_quoted|"]


# ------------------------------------------------------------ text and recap


@pytest.mark.parametrize("length", range(5, 40))
def test_a_cut_never_opens_a_spoiler(length: int) -> None:
    text = r"a \|| b ||" + "secret" * 10 + "||"
    short = cut(text, length)
    assert len(short) <= length
    if "s" in short:
        assert short.endswith("||")


def test_cut_leaves_short_and_closed_text_alone() -> None:
    assert cut("||x||", 5) == "||x||"
    assert cut("||x|| " + "y" * 20, 15) == "||x|| yyyyyy…"
    assert cut("z" * 9 + "||" + "s" * 20 + "||", 13) == "z" * 9 + "…"


def test_age_restricted_channels_are_not_public_for_the_recap(world: World) -> None:
    world.guild.channels = [world.public, world.hall]
    world.hall.is_nsfw = lambda: True
    assert public_channel_ids(world.guild) == ["100"]


@pytest.mark.parametrize("name", ["Asia", "America", "Nowhere/Here", "../x"])
def test_a_time_zone_folder_is_unknown_not_an_error(name: str) -> None:
    assert parse_timezone(name) is None
