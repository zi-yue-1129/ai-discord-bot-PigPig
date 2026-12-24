"""Hall of fame (名言堂) and the "who said this?" game."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import discord
import pytest

from cogs.community_lib.limits import CommunityLimits
from cogs.community_lib.store import CommunityStore
from cogs.quotes import STAR, GuessView, QuotesCog

GUILD_ID = 1


class Lang:
    def translate(self, guild_id: str, *keys: str, **kwargs: Any) -> str:
        return f"{keys[-1]}|" + "|".join(f"{k}={v}" for k, v in sorted(kwargs.items()))


class Permissions:
    def __init__(self, ok: bool) -> None:
        self.view_channel = self.read_message_history = ok
        self.manage_messages = False


class Channel:
    def __init__(self, guild: Any, channel_id: int, public: bool = True) -> None:
        self.guild, self.id, self.public = guild, channel_id, public
        self.type = discord.ChannelType.text
        self.overwrites: Dict[Any, Any] = {}
        self.messages: Dict[int, Any] = {}
        self.sent: List[Any] = []
        self.deleted: List[int] = []

    def permissions_for(self, who: Any) -> Permissions:
        return Permissions(self.public or who is not self.guild.default_role)

    def is_nsfw(self) -> bool:
        return False

    async def fetch_message(self, message_id: int) -> Any:
        if message_id not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="gone"), "gone")
        return self.messages[message_id]

    async def send(self, content: Any = None, **kwargs: Any) -> Any:
        self.sent.append(kwargs.get("embed") or content)
        return SimpleNamespace(id=9000 + len(self.sent))

    def get_partial_message(self, message_id: int) -> Any:
        async def delete() -> None:
            self.deleted.append(message_id)

        return SimpleNamespace(delete=delete)


class Reaction:
    def __init__(self, user_ids: List[int]) -> None:
        self.emoji, self.user_ids = STAR, user_ids
        self.count = len(user_ids)

    async def users(self, limit: int = 100):
        for user_id in self.user_ids:
            yield SimpleNamespace(id=user_id, bot=False)


def member(user_id: int) -> Any:
    return SimpleNamespace(id=user_id, bot=False, display_name=f"user{user_id}", display_avatar=None)


class World:
    def __init__(self, tmp_path: Any) -> None:
        self.guild = SimpleNamespace(id=GUILD_ID, default_role=object())
        self.members = {i: member(i) for i in range(10, 16)}
        self.guild.members = list(self.members.values())
        self.guild.get_member = self.members.get
        self.public = Channel(self.guild, 100)
        self.private = Channel(self.guild, 101, public=False)
        self.hall = Channel(self.guild, 102)
        channels = {c.id: c for c in (self.public, self.private, self.hall)}
        self.guild.get_channel = self.guild.get_channel_or_thread = channels.get
        self.events: List[tuple] = []
        bot = SimpleNamespace(get_guild=lambda _: self.guild, dispatch=lambda *args: self.events.append(args))
        self.store = CommunityStore(tmp_path / "community.db")
        self.store.update_settings(GUILD_ID, quotes_enabled=True, quotes_channel_id=102, quotes_threshold=2)
        self.cog = QuotesCog(bot, self.store, CommunityLimits(quotes_max_per_day=3))
        self.cog.lang_manager = Lang()

    def message(self, channel: Channel, message_id: int, author: int, fans: List[int], text: str = "hello") -> Any:
        message = SimpleNamespace(
            id=message_id, author=self.members[author], content=text, attachments=[], webhook_id=None,
            reactions=[Reaction(fans)], created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            jump_url=f"https://discord.com/channels/1/{channel.id}/{message_id}",
        )
        channel.messages[message_id] = message
        return message

    async def star(self, channel: Channel, message_id: int) -> None:
        await self.cog.on_raw_reaction_add(SimpleNamespace(
            guild_id=GUILD_ID, channel_id=channel.id, message_id=message_id, emoji=STAR, member=None,
        ))


@pytest.fixture
def world(tmp_path: Any) -> World:
    return World(tmp_path)


@pytest.mark.asyncio
async def test_enough_stars_from_others_adds_and_posts_once(world: World) -> None:
    world.message(world.public, 500, 10, [10, 11])  # the author's own star does not count
    await world.star(world.public, 500)
    assert world.store.read_quotes(GUILD_ID) == [] and world.hall.sent == []

    world.message(world.public, 500, 10, [10, 11, 12])
    await world.star(world.public, 500)
    await world.star(world.public, 500)
    assert [q.message_id for q in world.store.read_quotes(GUILD_ID)] == [500]
    assert len(world.hall.sent) == 1


@pytest.mark.asyncio
async def test_private_channels_hidden_members_and_the_daily_cap_are_left_out(world: World) -> None:
    world.message(world.private, 600, 10, [11, 12])
    await world.star(world.private, 600)
    world.store.set_optout(GUILD_ID, 13, True)
    world.message(world.public, 601, 13, [11, 12])
    await world.star(world.public, 601)
    assert world.store.read_quotes(GUILD_ID) == []

    for message_id in range(610, 615):
        world.message(world.public, message_id, 10, [11, 12])
        await world.star(world.public, message_id)
    assert len(world.store.read_quotes(GUILD_ID)) == 3


@pytest.mark.asyncio
async def test_deleting_the_message_removes_the_hall_post(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    await world.cog.on_raw_message_delete(SimpleNamespace(guild_id=GUILD_ID, message_id=500))
    assert world.store.read_quote(500) is None
    assert world.hall.deleted == [9001]


@pytest.mark.asyncio
async def test_a_deleted_hall_post_keeps_the_quote_down(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    await world.cog.on_raw_message_delete(SimpleNamespace(guild_id=GUILD_ID, message_id=9001))
    await world.star(world.public, 500)
    assert world.store.read_quote(500).removed and len(world.hall.sent) == 1


@pytest.mark.asyncio
async def test_opting_out_takes_the_members_quotes_down(world: World) -> None:
    world.message(world.public, 500, 10, [11, 12])
    await world.star(world.public, 500)
    await world.cog.on_member_hidden(GUILD_ID, 10)
    assert world.store.read_quotes(GUILD_ID) == [] and world.hall.deleted == [9001]


@pytest.mark.asyncio
async def test_guess_scores_only_right_answers_and_hides_the_author(world: World) -> None:
    for message_id, author in ((500, 10), (501, 11), (502, 12)):
        world.message(world.public, message_id, author, [13, 14], text=f"<@{author}> said")
        await world.star(world.public, message_id)
    world.cog.guess_seconds = 0.2
    shown: Dict[str, Any] = {}

    async def press(view: GuessView) -> None:
        for user_id, suspect in ((view.author_id, view.author_id), (13, view.author_id), (14, -1), (13, -1)):
            async def reply(*_: Any, **__: Any) -> None:
                return None

            interaction = SimpleNamespace(user=SimpleNamespace(id=user_id), response=SimpleNamespace(send_message=reply))
            await view._picker(suspect)(interaction)

    async def send(content: Any = None, **kwargs: Any) -> Any:
        if "view" not in kwargs:
            raise AssertionError(content)
        shown["question"] = kwargs["embed"].description
        asyncio.get_running_loop().create_task(press(kwargs["view"]))

        async def edit(**changes: Any) -> None:
            shown["answer"] = changes["embed"]

        return SimpleNamespace(edit=edit)

    await world.cog._play(world.guild, world.public, send)

    assert "<@" not in shown["question"]
    assert world.store.game_points(GUILD_ID) == [(13, 100)]
    assert shown["answer"].fields[-1].value == "guess_winners|users=<@13>"
    assert [event[0] for event in world.events] == ["game_scores_added"]


@pytest.mark.asyncio
async def test_the_ai_posts_one_quote_at_a_time_and_only_offers_a_round(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for message_id, author in ((500, 10), (501, 11), (502, 12)):
        world.message(world.public, message_id, author, [13, 14])
        await world.star(world.public, message_id)

    assert await world.cog.post_random(world.guild, world.public) == "posted"
    assert await world.cog.post_random(world.guild, world.public) == "busy"

    asker = world.members[13]
    assert await world.cog.propose_guess(world.guild, world.public, asker) == "asked"
    # Nothing starts until the member presses Confirm.
    assert not world.cog._rounds and not world.cog._playing
    view = world.cog._guess_asks[(GUILD_ID, 13)]

    quotes_module = sys.modules[QuotesCog.__module__]
    played: List[int] = []

    async def current(guild: Any, user_id: int) -> Any:
        return asker

    async def play(guild: Any, channel: Any, send: Any) -> None:
        played.append(channel.id)

    monkeypatch.setattr(quotes_module, "current_member", current)
    monkeypatch.setattr(quotes_module, "can_post", lambda channel, member: True)
    world.cog._play = play

    assert (await view.on_confirm()).startswith("guess_started")
    await asyncio.gather(*world.cog._rounds)
    await asyncio.sleep(0)
    assert played == [100] and not world.cog._playing

    world.store.update_settings(GUILD_ID, quotes_enabled=False)
    assert await world.cog.propose_guess(world.guild, world.public, asker) == "off"
