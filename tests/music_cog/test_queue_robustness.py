"""Song requests and song changes that used to lose songs or the voice channel."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, List

import discord
import pytest
from music_cog.helpers import (
    BOT_USER_ID,
    GUILD_ID,
    REQUESTER_ID,
    FakeVoiceClient,
    async_noop,
    make_interaction,
    make_member,
    make_song,
    post_player,
)
from music_cog.test_service import FakeYouTube

from cogs.music import YTMusic
from cogs.music_lib.context import PlaybackContext
from cogs.music_lib.queue_manager import PlayMode
from cogs.music_lib.ui.song_select import SongSelectView


class SlowYouTube(FakeYouTube):
    """Lookups that take a moment, so requests overlap."""

    async def resolve_stream(self, url: str, ctx: Any) -> tuple:
        await asyncio.sleep(0.01)
        return await super().resolve_stream(url, ctx)

    async def download_audio(self, url: str, folder: str, ctx: Any) -> tuple:
        self.downloaded.append(url)
        video_id = url.rsplit("/", 1)[-1]
        song = make_song(int(video_id[1:])) | {"url": url, "requester": ctx.user, "user_avatar": "https://example.invalid/a.png"}
        return song, None

    def get_thumbnail_url(self, video_id: str) -> str:
        return "https://example.invalid/t.jpg"


@pytest.fixture
def youtube(cog: YTMusic, monkeypatch: pytest.MonkeyPatch) -> SlowYouTube:
    fake = SlowYouTube()
    monkeypatch.setattr(cog, "youtube", fake)
    monkeypatch.setattr(cog, "_make_source", lambda guild_id, song, start_offset=0.0: (song["video_id"], start_offset))
    monkeypatch.setattr(cog, "_post_player", async_noop)
    return fake


def _requestable(index: int, ctx: PlaybackContext) -> dict:
    return make_song(index) | {"requester": ctx.user, "user_avatar": "https://example.invalid/a.png"}


async def _stop_tasks(cog: YTMusic) -> None:
    cog.state_manager.cancel_player_loop(GUILD_ID)
    await cog._cancel_disconnect_timer(GUILD_ID)
    await cog.prefetcher.cancel(GUILD_ID)


@pytest.mark.asyncio
async def test_two_song_changes_at_once_keep_both_songs(cog, ctx, voice_client, youtube, monkeypatch) -> None:
    for index in (1, 2):
        await cog.queue_manager.enqueue_request(GUILD_ID, _requestable(index, ctx))
    original = cog._get_next_song

    async def slow_next(*args: Any) -> Any:
        song = await original(*args)
        await asyncio.sleep(0.01)
        return song

    monkeypatch.setattr(cog, "_get_next_song", slow_next)

    await asyncio.gather(cog.play_next(ctx), cog.play_next(ctx))

    assert len(voice_client.sources) == 1
    assert [s["video_id"] for s in cog.queue_manager.get_queue_snapshot(GUILD_ID)] == ["v2"]
    await _stop_tasks(cog)


@pytest.mark.asyncio
async def test_stopping_while_a_song_is_prepared_drops_it(cog, ctx, voice_client, youtube, monkeypatch) -> None:
    await cog.queue_manager.enqueue_request(GUILD_ID, _requestable(1, ctx))
    original = cog._get_next_song

    async def stopped_meanwhile(*args: Any) -> Any:
        song = await original(*args)
        cog._session_ids[GUILD_ID] += 1
        return song

    monkeypatch.setattr(cog, "_get_next_song", stopped_meanwhile)

    await cog.play_next(ctx)

    assert voice_client.sources == []


@pytest.mark.asyncio
async def test_the_idle_timer_does_not_leave_while_a_request_is_looked_up(cog, ctx, guild, voice_client) -> None:
    voice_client.channel = SimpleNamespace(members=[ctx.user])
    ctx.user.bot = False
    async with cog.serving_request(guild):
        await cog._disconnect_after_delay(GUILD_ID, 0)
        assert not voice_client.disconnected

    # Nothing came of the request: the usual timer runs again.
    assert GUILD_ID in cog.disconnect_timers
    await cog._cancel_disconnect_timer(GUILD_ID)


@pytest.mark.asyncio
async def test_a_menu_choice_joins_again_and_streams(cog, ctx, guild, voice_client, youtube) -> None:
    ctx.user.voice.channel = SimpleNamespace(members=[ctx.user], id=5)

    async def connect() -> None:
        guild.voice_client = voice_client
        voice_client.channel = ctx.user.voice.channel

    ctx.user.voice.channel.connect = connect
    guild.voice_client = None
    youtube.stream_song = _requestable(7, ctx) | {"file_path": None, "stream_url": "https://example.invalid/s"}
    interaction = make_interaction(guild, ctx.channel, ctx.user)
    edits: List[dict] = []

    async def edit(**kwargs: Any) -> None:
        edits.append(kwargs)

    interaction.edit_original_response = edit
    view = SongSelectView(cog, [{"title": "x", "url": "https://youtu.be/v7", "duration": 1}], interaction)

    await view.children[0]._queue_selection(interaction, view, {"url": "https://youtu.be/v7"})

    assert youtube.downloaded == []
    assert [source[0] for source in voice_client.sources] == ["v7"]
    await _stop_tasks(cog)


@pytest.mark.asyncio
async def test_the_next_song_does_not_wait_for_recommendations(cog, ctx, voice_client, youtube, monkeypatch) -> None:
    order: List[str] = []

    async def fill(*args: Any, **kwargs: Any) -> int:
        order.append("recommend")
        return 0

    monkeypatch.setattr(cog, "_trigger_autoplay", fill)
    monkeypatch.setattr(cog, "_play_song", lambda *a: _record(order))
    cog.state_manager.update_state(GUILD_ID, autoplay=True)
    await cog.queue_manager.enqueue_request(GUILD_ID, _requestable(2, ctx))

    await cog._handle_after_play(ctx, _requestable(1, ctx))
    await asyncio.sleep(0)

    assert order == ["play", "recommend"]


async def _record(order: List[str]) -> None:
    order.append("play")


@pytest.mark.asyncio
async def test_a_panel_that_cannot_be_posted_does_not_skip_the_song(cog, ctx, voice_client, youtube, monkeypatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(cog, "_make_source", lambda guild_id, song, start_offset=0.0: song["video_id"])
    monkeypatch.setattr(cog, "youtube", youtube)

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise discord.HTTPException(SimpleNamespace(status=500, reason="oops"), "oops")

    monkeypatch.setattr(cog.ui_manager, "update_player_ui", broken, raising=False)
    monkeypatch.setattr("cogs.music.func.report_error", async_noop)
    await cog.queue_manager.enqueue_request(GUILD_ID, _requestable(1, ctx))

    await cog.play_next(ctx)

    assert voice_client.sources == ["v1"]
    await _stop_tasks(cog)


@pytest.mark.asyncio
async def test_a_prefetched_song_keeps_its_requester(cog, ctx, youtube) -> None:
    somebody_else = make_member(99, None)
    song = make_song(3) | {"file_path": None, "requester": somebody_else, "added_by": 99}

    await cog.prefetcher.ensure_downloaded(ctx, song)

    assert song["requester"] is somebody_else
    assert song["added_by"] == 99


@pytest.mark.asyncio
async def test_restarting_the_progress_bar_keeps_hold_of_the_new_updater(cog, player) -> None:
    message = await post_player(cog, player)
    view = cog.ui_manager.get_current_view(GUILD_ID)
    player.guild.voice_client.playing = True
    await asyncio.sleep(0.01)

    view.start_progress_updater(120, start_position=30)
    await asyncio.sleep(0.01)
    newest = view.update_task

    assert message is not None and newest is not None and not newest.done()
    view.stop_progress_updater()
    await asyncio.sleep(0.01)
    assert newest.done()


# --------------------------------------------------------------- saved players


def _restart_guild(voice_client: FakeVoiceClient, ctx: PlaybackContext) -> SimpleNamespace:
    ctx.user.bot = False
    voice = SimpleNamespace(id=5, members=[ctx.user])
    text = ctx.channel
    text.id = 6
    guild = SimpleNamespace(
        id=GUILD_ID, voice_client=None, me=ctx.user, name="guild",
        get_member=lambda member_id: ctx.user if member_id == REQUESTER_ID else None,
        get_channel=lambda channel_id: voice if channel_id == 5 else None,
        get_channel_or_thread=lambda channel_id: text if channel_id == 6 else None,
    )

    async def connect() -> None:
        voice_client.channel = voice
        guild.voice_client = voice_client

    voice.connect = connect
    return guild


@pytest.mark.asyncio
async def test_a_restart_carries_on_where_the_player_was(cog, ctx, voice_client, youtube, monkeypatch) -> None:
    guild = _restart_guild(voice_client, ctx)
    await guild.get_channel(5).connect()
    cog.bot.get_guild = lambda guild_id: guild
    monkeypatch.setattr(cog.audio_manager, "cleanup_guild_files", async_noop)
    playing = PlaybackContext(guild=guild, channel=ctx.channel, user=ctx.user)
    cog.state_manager.update_state(
        GUILD_ID, current_song=_requestable(1, ctx), playback_ctx=playing, position=42.0, autoplay=True, volume=0.4
    )
    await cog.queue_manager.enqueue_request(GUILD_ID, _requestable(2, ctx))
    cog.queue_manager.set_play_mode(GUILD_ID, PlayMode.LOOP_QUEUE)
    cog.save_sessions()

    # The new process: empty memory, not in a voice channel.
    guild.voice_client = None
    cog.state_manager.clear_state(GUILD_ID)
    cog.queue_manager.clear_guild_data(GUILD_ID)

    await cog.restore_sessions()

    state = cog.state_manager.get_state(GUILD_ID)
    assert voice_client.sources == [("v1", 42.0)]
    assert state.current_song["video_id"] == "v1" and state.current_song["requester"] is ctx.user
    assert [s["video_id"] for s in cog.queue_manager.get_queue_snapshot(GUILD_ID)] == ["v2"]
    assert cog.queue_manager.get_play_mode(GUILD_ID) == PlayMode.LOOP_QUEUE
    assert state.autoplay and state.volume == 0.4
    await _stop_tasks(cog)


@pytest.mark.asyncio
async def test_an_old_or_abandoned_player_is_not_resumed(cog, ctx, voice_client, monkeypatch) -> None:
    guild = _restart_guild(voice_client, ctx)
    cog.bot.get_guild = lambda guild_id: guild
    snapshot = {"voice_channel_id": 5, "text_channel_id": 6}
    cog.sessions.save(GUILD_ID, snapshot)
    guild.get_channel(5).members.clear()

    await cog.restore_sessions()

    assert guild.voice_client is None and cog.sessions.load_all() == []

    cog.sessions.save(GUILD_ID, snapshot)
    monkeypatch.setattr(time, "time", lambda: 10**12)
    await cog.restore_sessions()
    assert guild.voice_client is None


@pytest.mark.asyncio
async def test_stopping_forgets_the_saved_player_but_a_shutdown_keeps_it(cog, ctx) -> None:
    cog.sessions.save(GUILD_ID, {"a": 1})
    cog.bot.is_closed = lambda: True
    await cog._cleanup_voice_session(GUILD_ID)
    assert cog.sessions.load_all()

    cog.bot.is_closed = lambda: False
    await cog._cleanup_voice_session(GUILD_ID)
    assert cog.sessions.load_all() == []
