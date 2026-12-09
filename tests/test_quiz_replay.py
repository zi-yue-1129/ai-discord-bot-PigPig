"""Play again continues in the thread the finished game was played in, and falls back with a note."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from cogs.games import GamesCog
from cogs.games_lib.discord_quiz import QuizAgainView
from cogs.games_lib.quiz import QuizSession
import test_games
from test_games import GUILD_ID, FakeChannel, FakeGuild

# Reuse the games suite fixtures (pytest finds fixtures by their module attribute).
store = test_games.store
cog = test_games.cog

THREAD_ID = 600


class ReplayThread(FakeChannel):
    """A game thread whose state the tests control."""

    def __init__(self, *, archived: bool = False, locked: bool = False, reopen_forbidden: bool = False, manage: bool = False) -> None:
        super().__init__({})
        self.id = THREAD_ID
        self.type = discord.ChannelType.public_thread
        self.archived, self.locked, self.manage = archived, locked, manage
        self.reopen_forbidden = reopen_forbidden
        self.edits: list[dict] = []

    def permissions_for(self, member: Any) -> discord.Permissions:
        return discord.Permissions(
            view_channel=True, read_message_history=True, send_messages_in_threads=True, embed_links=True,
            manage_threads=self.manage,
        )

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)
        if self.reopen_forbidden:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no manage_threads")
        self.archived = False


def _setup(cog: GamesCog, thread: Any = None) -> tuple[FakeGuild, FakeChannel, SimpleNamespace, QuizSession]:
    guild = FakeGuild()
    guild.me = SimpleNamespace(id=1)
    if thread is not None:
        guild.channels = {**FakeGuild.channels, THREAD_ID: thread}
    origin = FakeChannel({})
    host = SimpleNamespace(id=10, mention="<@10>")
    session = QuizSession(host.id)
    return guild, origin, host, session


@pytest.mark.asyncio
async def test_play_again_asks_for_the_thread_the_game_was_played_in(cog: GamesCog) -> None:
    calls: list[dict] = []

    async def start_game(game: str, guild: Any, channel: Any, host: Any, rounds: int = 5, **options: Any) -> None:
        calls.append({"channel": channel, **options})

    cog.start_game = start_game  # type: ignore[method-assign]
    origin, thread = SimpleNamespace(id=500), SimpleNamespace(id=THREAD_ID)
    view = QuizAgainView(cog, SimpleNamespace(id=GUILD_ID), origin, 5, 7, True, play_in=thread)
    interaction = SimpleNamespace(user=SimpleNamespace(id=33), response=SimpleNamespace(defer=_noop))

    await view.children[0].callback(interaction)

    assert calls[0]["channel"] is origin, "privacy, claims and memory filters stay with the origin channel"
    assert calls[0]["play_in"] is thread and calls[0]["this_channel"] is True and calls[0]["days"] == 7


async def _noop(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_an_open_thread_is_reserved_and_reused(cog: GamesCog) -> None:
    thread = ReplayThread()
    guild, origin, host, session = _setup(cog, thread)

    reused = await cog._reuse_thread(guild, origin, thread, host, session)

    assert reused is thread and thread.edits == [] and origin.sent_text == []
    assert THREAD_ID in cog.limits.running and cog._quizzes[THREAD_ID] is session and session.thread_id == THREAD_ID
    cog._leave_game_channel(origin, session)
    assert THREAD_ID not in cog.limits.running and THREAD_ID not in cog._quizzes


@pytest.mark.asyncio
async def test_an_archived_thread_is_reopened(cog: GamesCog) -> None:
    thread = ReplayThread(archived=True)
    guild, origin, host, session = _setup(cog, thread)

    assert await cog._reuse_thread(guild, origin, thread, host, session) is thread
    assert thread.edits == [{"archived": False}] and thread.archived is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    {"archived": True, "reopen_forbidden": True},  # cannot reopen without manage_threads
    {"locked": True},                              # locked and the bot cannot manage it
])
async def test_an_unusable_thread_falls_back_with_a_note_and_releases_it(cog: GamesCog, state: dict) -> None:
    thread = ReplayThread(**state)
    guild, origin, host, session = _setup(cog, thread)

    assert await cog._reuse_thread(guild, origin, thread, host, session) is None

    assert origin.sent_text == ["replay_thread_unavailable|"]
    assert THREAD_ID not in cog.limits.running and THREAD_ID not in cog._quizzes and session.thread_id is None


@pytest.mark.asyncio
async def test_a_deleted_thread_falls_back_with_a_note(cog: GamesCog) -> None:
    thread = ReplayThread()
    guild, origin, host, session = _setup(cog)  # the guild no longer knows the thread: it was deleted

    assert await cog._reuse_thread(guild, origin, thread, host, session) is None

    assert origin.sent_text == ["replay_thread_unavailable|"]
    assert THREAD_ID not in cog.limits.running and THREAD_ID not in cog._quizzes


@pytest.mark.asyncio
async def test_a_thread_another_game_is_using_is_not_taken(cog: GamesCog) -> None:
    guild, origin, host, session = _setup(cog, ReplayThread())
    other = QuizSession(99)
    cog.limits.running.add(THREAD_ID)
    cog._quizzes[THREAD_ID] = other

    assert await cog._reuse_thread(guild, origin, ReplayThread(), host, session) is None

    assert cog._quizzes[THREAD_ID] is other and THREAD_ID in cog.limits.running, "the other game keeps its claim"
    assert origin.sent_text == ["replay_thread_unavailable|"]


@pytest.mark.asyncio
async def test_no_thread_to_reuse_means_no_note(cog: GamesCog) -> None:
    guild, origin, host, session = _setup(cog)

    assert await cog._reuse_thread(guild, origin, None, host, session) is None
    assert await cog._reuse_thread(guild, origin, origin, host, session) is None
    assert origin.sent_text == []


@pytest.mark.asyncio
async def test_entering_a_reused_thread_opens_no_new_thread_and_posts_no_intro(cog: GamesCog) -> None:
    guild, origin, host, session = _setup(cog)
    thread = ReplayThread()
    origin.create_thread = None  # would raise if called

    playing = await cog._enter_game_channel(guild, origin, host, session, thread)

    assert playing is thread and thread.sent_text == []


@pytest.mark.asyncio
async def test_a_replay_plays_in_the_same_thread_end_to_end(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    """start_game(play_in=...) announces and plays in the thread, then frees the thread, origin and host."""
    thread = ReplayThread()
    guild = FakeGuild()
    guild.me = SimpleNamespace(id=1)
    guild.channels = {**FakeGuild.channels, THREAD_ID: thread}
    origin = FakeChannel({})
    origin.permissions_for = lambda member: discord.Permissions(view_channel=True, send_messages=True, embed_links=True)  # type: ignore[method-assign]
    host = SimpleNamespace(id=10, mention="<@10>")
    played: list[Any] = []

    async def run_quiz(channel: Any, guild: Any, questions: Any, **kwargs: Any) -> None:
        played.append((channel, kwargs["here"], kwargs["replay"].play_in))
        assert THREAD_ID in cog.limits.running and 500 in cog.limits.running

    async def stream(*args: Any, **kwargs: Any) -> Any:
        for question in ():
            yield question

    monkeypatch.setattr(cog, "run_quiz", run_quiz)
    monkeypatch.setattr(cog, "question_stream", stream)
    monkeypatch.setattr(cog, "host_may_play", lambda channel, member: True)

    assert await cog.start_game("quiz", guild, origin, host, 3, play_in=thread) is None
    await asyncio.wait_for(asyncio.gather(*list(cog._tasks)), timeout=5)

    assert played == [(thread, 500, thread)], "plays in the thread, privacy judged from the origin, replay returns there"
    assert thread.sent_text == ["preparing|rounds=3|user=<@10>"] and origin.sent_text == []
    assert not cog.limits.running and not cog.limits.hosts and not cog._quizzes
