"""Regression tests for the 2026-12-23 music review."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import discord
import pytest
from music_cog.conftest import (  # noqa: F401 - pytest fixtures
    cog, ctx, editable_channel, guild, player, requester, text_channel, voice_channel, voice_client,
)
from music_cog.helpers import (
    BOT_USER_ID, GUILD_ID, EditableMessage, FakeMessage, async_noop, make_interaction, make_member, make_song,
    post_player,
)

import cogs.music as music_module
from cogs.music_lib import sources, youtube
from cogs.music_lib.queue_manager import PlayMode
from cogs.music_lib.session_store import dump_song, load_song
from cogs.music_lib.sources import classify_url, expand_short_link
from cogs.music_lib.youtube import YouTubeManager

ALLOWED = ("youtube.com", "youtu.be", "soundcloud.com")


def _classify(link: str) -> str:
    return classify_url(link, allowed_hosts=ALLOWED, spotify_enabled=True)


@pytest.fixture
def audio(cog: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Songs play without FFmpeg."""
    monkeypatch.setattr(cog.audio_manager, "create_audio_source", lambda song, **kwargs: song)
    monkeypatch.setattr(cog.prefetcher, "schedule", lambda ctx: None)
    # The channel of the shared fakes has no member list; count it as occupied.
    monkeypatch.setattr(cog, "_has_listeners", lambda voice_client: True)


# ---------------------------------------------------------------------- SSRF


@pytest.mark.parametrize("link", [
    "https://consent.youtube.com/m?continue=http%3A%2F%2F127.0.0.1%3A8080%2Fx",
    "https://accounts.youtube.com/x?continue=http://127.0.0.1/",
    "https://www.youtube.com/redirect?q=http://127.0.0.1/&list=PL1",
    "https://w.soundcloud.com/player/?url=http://127.0.0.1/",
    "https://evil.youtu.be/abc",
])
def test_forwarding_hosts_are_never_opened(link: str) -> None:
    assert _classify(link) == "search"


@pytest.mark.parametrize("link, kind", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "video"),
    ("youtube.com/shorts/dQw4w9WgXcQ", "video"),
    ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "video"),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "video"),
    ("https://youtu.be/dQw4w9WgXcQ?si=abc", "video"),
    ("https://www.youtube.com/@channel/live", "video"),
    ("https://music.youtube.com/playlist?list=PL1", "playlist"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1", "playlist"),
    ("https://soundcloud.com/a/b", "video"),
    ("https://api-v2.soundcloud.com/tracks/123", "video"),
    ("https://soundcloud.com/a/sets/b", "playlist"),
])
def test_music_links_still_work(link: str, kind: str) -> None:
    assert _classify(link) == kind


@pytest.mark.parametrize("link", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?list=PLabcdefghijklmnop",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://music.youtube.com/playlist?list=PLabcdefghijklmnop",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ",
    "https://soundcloud.com/a/b",
    "https://soundcloud.com/a/sets/b",
])
def test_yt_dlp_keeps_an_extractor_for_every_music_link(link: str) -> None:
    ydl = youtube._youtube_dl({"quiet": True})
    assert any(extractor.suitable(link) for extractor in ydl._ies.values())
    assert "Generic" not in ydl._ies
    assert not any(extractor.suitable("http://127.0.0.1/x") for extractor in ydl._ies.values())
    assert ydl.params["max_filesize"] > 0


@pytest.mark.asyncio
async def test_a_consent_link_does_not_reach_the_local_network(ctx: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hits: List[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args: Any) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        async def no_sleep(seconds: float) -> None:
            return None

        monkeypatch.setattr(youtube, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": no_sleep}))
        manager = YouTubeManager()
        link = f"https://consent.youtube.com/m?continue=http%3A%2F%2F127.0.0.1%3A{server.server_port}%2Fx.mp3"
        assert await manager.resolve_stream(link, ctx) == (None, None)
        info, error = await manager.download_audio(link, str(tmp_path), ctx)
        assert info is None and error
        assert (await manager.list_playlist(link))[0] is None
    finally:
        server.shutdown()
        server.server_close()
    assert hits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("target, expected", [
    ("https://soundcloud.com/a/b?si=1", "https://soundcloud.com/a/b?si=1"),
    ("http://127.0.0.1/a/b", "https://on.soundcloud.com/AbC"),
    (None, "https://on.soundcloud.com/AbC"),
])
async def test_a_soundcloud_share_link_leads_only_to_soundcloud(monkeypatch: pytest.MonkeyPatch, target: Any, expected: str) -> None:
    monkeypatch.setattr(sources, "_redirect_target", lambda url, timeout: target)
    assert await expand_short_link("https://on.soundcloud.com/AbC") == expected


def test_a_redirect_is_read_but_not_followed() -> None:
    hits: List[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/secret")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert sources._redirect_target(f"{base}/short", 5) == f"{base}/secret"
    finally:
        server.shutdown()
        server.server_close()
    assert hits == ["/short"]


# ------------------------------------------------------------------ downloads


@pytest.mark.asyncio
async def test_the_same_song_is_downloaded_once(ctx: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    running, downloads = [], []

    class FakeYDL:
        def __init__(self, options: dict) -> None:
            self.options = options

        def __enter__(self) -> "FakeYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict:
            return {"id": "vid", "title": "t", "duration": None}

        def download(self, urls: list) -> None:
            assert not running
            running.append(1)
            threading.Event().wait(0.1)
            (tmp_path / "vid.mp3").write_bytes(b"x")
            downloads.append(urls)
            running.pop()

    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(youtube.subprocess, "run", lambda *args, **kwargs: None)
    manager = YouTubeManager()

    results = await asyncio.gather(*(manager.download_audio("https://youtu.be/vid", str(tmp_path), ctx) for _ in range(2)))

    assert len(downloads) == 1
    assert [error for _, error in results] == [None, None]
    assert {info["file_path"] for info, _ in results} == {str(tmp_path / "vid.mp3")}
    assert results[0][0]["duration"] == 0
    assert manager.downloads == {}


@pytest.mark.asyncio
async def test_playlists_are_read_up_to_a_limit(ctx: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[dict] = []

    class FakeYDL:
        def __init__(self, options: dict) -> None:
            seen.append(options)

        def __enter__(self) -> "FakeYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict:
            return {"entries": [{"id": "a", "url": "u"}, {"id": "b", "url": "u", "title": None, "duration": None}]}

    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", FakeYDL)
    manager = YouTubeManager()
    monkeypatch.setattr(manager, "download_audio", lambda *args: asyncio.sleep(0, (None, "x")))

    songs, _ = await manager.download_playlist("https://www.youtube.com/playlist?list=PL1", str(tmp_path), ctx)

    assert seen[0]["playlistend"] == youtube.MAX_PLAYLIST_TRACKS
    assert songs[0]["duration"] == 0 and songs[0]["title"]


@pytest.mark.asyncio
async def test_the_playlist_buffer_is_capped(cog: Any, ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def huge(*args: Any) -> tuple:
        return [{"video_id": f"x{i}", "title": "t"} for i in range(1500)], None

    cog.youtube = SimpleNamespace(download_playlist=huge)
    limit = cog.queue_manager.MAX_BUFFERED_SONGS

    added, total, failure = await cog.service.enqueue_playlist(ctx, "https://www.youtube.com/playlist?list=PL1")
    assert (len(added), total, failure) == (5, limit + 5, None)
    _, _, failure = await cog.service.enqueue_playlist(ctx, "https://www.youtube.com/playlist?list=PL1")
    assert failure.reason == "queue_full"
    assert len(cog.queue_manager.guild_playlists[GUILD_ID]) == limit


# --------------------------------------------------------- channel ownership


@pytest.mark.asyncio
async def test_play_from_another_channel_between_two_songs_does_not_move_the_bot(
    cog: Any, guild: Any, text_channel: Any, voice_client: Any
) -> None:
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(1))
    interaction = make_interaction(guild, text_channel, make_member(9, object()))

    await cog.play.callback(cog, interaction, "song", False)

    assert voice_client.moved_to is None
    assert "not_in_channel" in interaction.response.sent[0]["args"][0]


@pytest.mark.asyncio
async def test_a_song_being_prepared_keeps_the_bot_in_its_channel(cog: Any, ctx: Any, guild: Any, voice_client: Any) -> None:
    cog.state_manager.get_state(GUILD_ID).preparing = make_song(1)
    outsider = SimpleNamespace(guild=guild, channel=None, user=make_member(9, object()))
    assert (await cog.service._ensure_voice(outsider)).reason == "not_in_bot_channel"
    cog.state_manager.get_state(GUILD_ID).preparing = None
    assert await cog.service._ensure_voice(outsider) is None
    assert voice_client.moved_to is not None


# ------------------------------------------------------- the loop cancels itself


@pytest.mark.asyncio
async def test_everyone_leaving_during_preparation_starts_the_leave_timer(
    cog: Any, ctx: Any, audio: None, voice_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def button_state() -> None:
        await asyncio.sleep(0)

    view = SimpleNamespace(update_button_state=button_state)
    cog.ui_manager.get_current_view = lambda guild_id: view
    monkeypatch.setattr(cog, "_has_listeners", lambda voice_client: False)
    monkeypatch.setattr(cog, "_post_player", async_noop)
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2))

    async def loop() -> None:
        cog.state_manager.get_state(GUILD_ID).player_loop_task = asyncio.current_task()
        await cog.play_next(ctx)

    await asyncio.create_task(loop())

    assert voice_client.paused
    assert GUILD_ID in cog.disconnect_timers
    await cog._cancel_disconnect_timer(GUILD_ID)
    cog.state_manager.cancel_player_loop(GUILD_ID)


@pytest.mark.asyncio
async def test_giving_up_tells_the_channel_and_starts_the_leave_timer(cog: Any, ctx: Any, text_channel: Any) -> None:
    async def fails(*args: Any) -> tuple:
        return None, "broken"

    cog.youtube = SimpleNamespace(download_audio=fails)
    for index in range(4):
        song = make_song(index) | {"file_path": None, "video_id": f"missing{index}"}
        await cog.queue_manager.add_to_queue(GUILD_ID, song)

    async def loop() -> None:
        cog.state_manager.get_state(GUILD_ID).player_loop_task = asyncio.current_task()
        await cog.play_next(ctx)

    await asyncio.create_task(loop())

    assert len(text_channel.sent) == 1
    assert GUILD_ID in cog.disconnect_timers
    assert cog.state_manager.get_state(GUILD_ID).preparing is None
    await cog._cancel_disconnect_timer(GUILD_ID)


# ------------------------------------------------------------- lost connections


@pytest.mark.asyncio
async def test_a_kick_is_cleaned_up_once_the_connection_is_closed(cog: Any, guild: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep
    monkeypatch.setattr(music_module.asyncio, "sleep", lambda seconds, *args: real_sleep(0))
    cog.state_manager.update_state(GUILD_ID, current_song=make_song(1))
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2))
    me = SimpleNamespace(id=BOT_USER_ID, guild=guild)

    await cog.on_voice_state_update(me, SimpleNamespace(channel=object()), SimpleNamespace(channel=None))
    assert not cog.queue_manager.is_queue_empty(GUILD_ID)
    guild.voice_client = None
    await asyncio.gather(*cog._background_tasks)

    assert cog.queue_manager.is_queue_empty(GUILD_ID)
    assert cog.state_manager.get_state(GUILD_ID).current_song is None


# --------------------------------------------------------------- unknown length


@pytest.mark.asyncio
async def test_a_song_of_unknown_length_does_not_break_the_player(cog: Any, player: Any) -> None:
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2) | {"duration": None})
    cog.state_manager.get_state(GUILD_ID).show_queue = True
    assert cog.queue_menu_options(GUILD_ID)[0].description.startswith("00:00")
    message = await post_player(cog, player)
    assert message is not None
    cog.ui_manager.get_current_view(GUILD_ID).stop_progress_updater()
    restored = load_song(dump_song({"url": "u", "video_id": "v", "duration": None, "title": None}), None)
    assert restored["duration"] == 0 and restored["title"] == "u"


# ------------------------------------------------------------------- restarts


@pytest.mark.asyncio
async def test_a_song_being_downloaded_is_saved_first(cog: Any, ctx: Any, voice_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    voice_client.channel = SimpleNamespace(id=5)
    ctx = SimpleNamespace(guild=ctx.guild, channel=SimpleNamespace(id=6), user=ctx.user)
    saved: List[dict] = []

    async def ensure(ctx: Any, song: dict) -> tuple:
        saved.append(cog._snapshot(GUILD_ID, voice_client))
        raise RuntimeError("stop here")

    monkeypatch.setattr(cog.prefetcher, "ensure_downloaded", ensure)
    missing = {"file_path": None, "resume_at": 30.0, "play_event_id": 4}
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(1) | missing | {"video_id": "missing1"})
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2) | {"file_path": None, "video_id": "missing2"})
    # The song before it was left half-way (skipped): it must not come back.
    cog.state_manager.update_state(GUILD_ID, current_song=make_song(3), position=20.0)

    async def play() -> None:
        with pytest.raises(RuntimeError):
            await cog._get_next_song(ctx, GUILD_ID, True)

    await play()

    assert saved[0]["current"]["video_id"] == "missing1"
    assert saved[0]["current"]["resume_at"] == 30.0
    assert [song["video_id"] for song in saved[0]["queue"]] == ["missing2"]


# --------------------------------------------------------------------- DJ rule


@pytest.mark.asyncio
async def test_insert_does_not_bypass_the_dj_role(cog: Any, ctx: Any, voice_client: Any) -> None:
    others = make_member(99, voice_client.channel)
    voice_client.channel = SimpleNamespace(id=5, members=[ctx.user, others], name="v")
    voice_client.playing = True
    cog.store.update_settings(GUILD_ID, dj_role_id=555)
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(1, added_by=99))
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2, added_by=99))

    async def info(url: str, ctx: Any) -> tuple:
        return make_song(2) | {"added_by": None}, None

    cog.youtube = SimpleNamespace(get_video_info_without_download=info)
    await cog.service.enqueue_video(ctx, "https://youtu.be/v2", play_next=True)
    queue = cog.queue_manager.get_queue_snapshot(GUILD_ID)
    assert [(song["video_id"], song["added_by"]) for song in queue] == [("v1", 99), ("v2", 99)]

    # A DJ may move it, but it stays the other person's request.
    ctx.user.roles = [SimpleNamespace(id=555)]
    await cog.service.enqueue_video(ctx, "https://youtu.be/v2", play_next=True)
    queue = cog.queue_manager.get_queue_snapshot(GUILD_ID)
    assert [(song["video_id"], song["added_by"]) for song in queue] == [("v2", 99), ("v1", 99)]


# --------------------------------------------------------- stop while preparing


@pytest.mark.asyncio
async def test_stop_during_the_lookup_drops_the_song(cog: Any, ctx: Any, guild: Any, voice_client: Any) -> None:
    voice_client.playing = True

    async def lookup(url: str, folder: str, ctx: Any) -> tuple:
        await cog._cleanup_voice_session(GUILD_ID)
        guild.voice_client = None
        return make_song(1), None

    cog.youtube = SimpleNamespace(download_audio=lookup)
    info, failure = await cog.service.enqueue_video(ctx, "https://youtu.be/v1")

    assert info is None and failure.reason == "stopped_meanwhile"
    assert cog.queue_manager.is_queue_empty(GUILD_ID)


@pytest.mark.asyncio
async def test_stop_while_the_player_is_posted_leaves_no_panel(
    cog: Any, ctx: Any, audio: None, guild: Any, voice_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = FakeMessage()

    async def post(ctx: Any, song: dict) -> FakeMessage:
        await cog._cleanup_voice_session(GUILD_ID)
        cog.state_manager.get_state(GUILD_ID).ui_messages.append(panel)
        return panel

    monkeypatch.setattr(cog, "_post_player", post)
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(1))
    await cog.play_next(ctx)

    state = cog.state_manager.get_state(GUILD_ID)
    assert panel.deleted and state.ui_messages == []
    assert state.current_song is None and not voice_client.playing


@pytest.mark.asyncio
async def test_a_discord_error_while_deleting_a_panel_does_not_stop_the_clean_up(cog: Any) -> None:
    class Broken:
        async def delete(self) -> None:
            raise discord.DiscordServerError(SimpleNamespace(status=503, reason="x"), "x")

    cog.state_manager.update_state(GUILD_ID, current_song=make_song(1), ui_messages=[Broken()])
    await cog.queue_manager.add_to_queue(GUILD_ID, make_song(2))

    await cog._cleanup_voice_session(GUILD_ID)

    assert cog.queue_manager.is_queue_empty(GUILD_ID)
    assert cog.state_manager.get_state(GUILD_ID).current_song is None


# ------------------------------------------------------------- panels and loops


@pytest.mark.asyncio
async def test_a_reposted_panel_is_removed_by_the_next_song(cog: Any, player: Any) -> None:
    await post_player(cog, player)
    view = cog.ui_manager.get_current_view(GUILD_ID)
    view.stop_progress_updater()
    reposted = EditableMessage()
    view._adopt_message(reposted)
    assert cog.state_manager.get_state(GUILD_ID).current_message is reposted

    await post_player(cog, player, 2)
    cog.ui_manager.get_current_view(GUILD_ID).stop_progress_updater()

    assert reposted.deleted


@pytest.mark.asyncio
async def test_previous_in_loop_queue_mode_adds_no_copy(cog: Any, ctx: Any, voice_client: Any) -> None:
    voice_client.playing = True
    cog.queue_manager.set_play_mode(GUILD_ID, PlayMode.LOOP_QUEUE)
    first, second, third = make_song(1), make_song(2), make_song(3)
    for song in (third, first):
        await cog.queue_manager.add_to_queue(GUILD_ID, song)
    cog.state_manager.update_state(GUILD_ID, current_song=second, history=[first])

    assert (await cog.service.previous(ctx)).ok

    assert [song["video_id"] for song in cog.queue_manager.get_queue_snapshot(GUILD_ID)] == ["v1", "v3"]
