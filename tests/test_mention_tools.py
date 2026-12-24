"""AI tools for /missed, "summarize from here", /event reschedule and /quote."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List

import discord
import pytest

import addons.visibility as visibility
from cogs.events_lib.store import CANCELLED, GOING
from llm import tools_factory
from llm.tools.catchup_tools import CatchupTools
from llm.tools.community_tools import EventTools, QuoteTools
from tests.test_action_tools import (  # noqa: F401  (fixtures)
    GUILD_ID, HOST_ID, NOW, FakeInteraction, _tools, public_flag, world,
)

CHANNEL_ID = 100


def _message(message_id: int, author_id: int, text: str, bot: bool = False) -> Any:
    return SimpleNamespace(
        id=message_id, content=text, author=SimpleNamespace(id=author_id, display_name=f"user{author_id}", bot=bot),
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc), jump_url=f"https://discord.com/x/{message_id}",
        attachments=[], stickers=[], embeds=[], message_snapshots=[], reference=None, type=discord.MessageType.default,
    )


class History:
    id = CHANNEL_ID

    def __init__(self, messages: List[Any]) -> None:
        self.messages = messages  # oldest first

    def permissions_for(self, member: Any) -> Any:
        return SimpleNamespace(view_channel=True, read_message_history=True)

    async def history(self, limit: int, before: Any, after: Any = None, oldest_first: bool = False) -> Any:
        found = [m for m in self.messages if m.id < before.id and (after is None or m.id > after.id)]
        for message in list(reversed(found))[:limit]:
            yield message


def _event_of(world: SimpleNamespace, creator_id: int = HOST_ID) -> Any:
    event_id = world.store.add(GUILD_ID, 500, creator_id, "raid", NOW + 3600, 0, 15, NOW)
    world.store.set_message(event_id, 4000 + event_id)
    return world.store.get(event_id)


def _catchup(monkeypatch: pytest.MonkeyPatch, messages: List[Any], reply_to: Any = None, hidden: Any = frozenset()) -> Any:
    import cogs.summarizer

    monkeypatch.setattr(cogs.summarizer, "hidden_authors", lambda bot, guild_id: None if hidden is None else set(hidden))
    monkeypatch.setattr(visibility, "can_read", lambda channel, member: True)
    reference = SimpleNamespace(message_id=reply_to, channel_id=CHANNEL_ID) if reply_to else None
    trigger = SimpleNamespace(
        id=1000, guild=SimpleNamespace(id=GUILD_ID), author=SimpleNamespace(id=1),
        channel=History(messages), reference=reference,
    )
    bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(MAX_CHAR_COUNT=15000) if name == "SummarizerCog" else None)
    (tool,) = CatchupTools(SimpleNamespace(message=trigger, bot=bot)).get_tools()
    trigger.channel.public = True
    return tool.coroutine


SAID = [
    _message(1, 2, "old news"), _message(2, 1, "my last words"), _message(3, 2, "@everyone <b> party"),
    _message(4, 3, "secret"), _message(5, 9, "beep", bot=True), _message(6, 2, "see you"),
]


@pytest.mark.asyncio
async def test_missed_stops_at_the_askers_message_and_leaves_hidden_members_out(monkeypatch: pytest.MonkeyPatch) -> None:
    text = await _catchup(monkeypatch, SAID, hidden={3})()

    assert text.startswith("2 messages since their last message here")
    assert "party" in text and text.index("party") < text.index("see you")
    assert "@everyone" not in text and "<b>" not in text
    for absent in ("old news", "my last words", "secret", "beep"):
        assert absent not in text


@pytest.mark.asyncio
async def test_from_the_replied_message_includes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    text = await _catchup(monkeypatch, SAID, reply_to=2)("replied_message")

    assert "my last words" in text and "old news" not in text
    assert "did not reply" in await _catchup(monkeypatch, SAID)("replied_message")
    assert "of this channel" in await _catchup(monkeypatch, SAID)("https://discord.com/channels/42/555/2")


@pytest.mark.asyncio
async def test_nothing_is_retold_without_the_optout_list_or_to_a_narrower_audience(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "not available" in await _catchup(monkeypatch, SAID, hidden=None)()

    read = _catchup(monkeypatch, SAID)
    monkeypatch.setattr(visibility, "audience_can_read", lambda channel: False)
    text = await read()
    assert "/missed" in text and "party" not in text


@pytest.mark.asyncio
async def test_the_event_moves_only_when_the_host_presses_confirm(world: SimpleNamespace) -> None:
    event = _event_of(world)
    move = _tools(world, EventTools)["reschedule_event"].coroutine

    assert "Confirm" in await move(event_id=event.id, time="7200")
    question = world.here.messages[-1]
    assert world.store.get(event.id).starts_at == NOW + 3600

    view = question.kwargs["view"]
    assert not await view.interaction_check(FakeInteraction(99, question))
    press = FakeInteraction(HOST_ID, question)
    await view.confirm.callback(press)
    assert world.store.get(event.id).starts_at == NOW + 7200
    assert "rescheduled" in press.edits[-1]["content"]


@pytest.mark.asyncio
async def test_only_the_host_or_an_event_manager_is_asked_and_it_is_checked_again(world: SimpleNamespace) -> None:
    others = _event_of(world, creator_id=3)
    move = _tools(world, EventTools)["reschedule_event"].coroutine
    assert "Only the host" in await move(event_id=others.id, time="7200")
    assert not world.here.messages

    mine = _event_of(world)
    await move(event_id=mine.id, time="7200")
    view = world.here.messages[-1].kwargs["view"]
    world.store.cancel(mine.id)
    press = FakeInteraction(HOST_ID, world.here.messages[-1])
    await view.confirm.callback(press)
    assert press.edits[-1]["content"].startswith("not_found")
    assert world.store.get(mine.id).status == CANCELLED


def test_the_quote_tools_are_community_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = SimpleNamespace(get_cog=lambda name: object())
    runtime = SimpleNamespace(message=SimpleNamespace(guild=SimpleNamespace(id=1)), bot=bot)
    tools = QuoteTools(runtime).get_tools()

    assert [t.name for t in tools] == ["show_hall_of_fame_quote", "start_quote_guess"]
    assert {tools_factory.tool_group(t) for t in tools} == {"community"}


@pytest.mark.asyncio
async def test_a_role_gated_channel_is_read_when_every_viewer_has_the_history(monkeypatch: pytest.MonkeyPatch) -> None:
    read = _catchup(monkeypatch, SAID)
    monkeypatch.setattr(visibility, "audience_can_read", lambda channel: False)
    viewers = [SimpleNamespace(id=1, bot=False), SimpleNamespace(id=2, bot=False)]
    monkeypatch.setattr(History, "guild", SimpleNamespace(chunked=True, members=viewers), raising=False)
    # As in a voice channel: ``members`` is only who is connected, not everyone who can see it.
    monkeypatch.setattr(History, "members", viewers[:1], raising=False)
    assert "see you" in await read()

    monkeypatch.setattr(visibility, "can_read", lambda channel, member: member.id != 2)
    assert "/missed" in await read()
