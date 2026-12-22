"""Mixed video-and-list links, loudness normalisation and the most played chart."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest
import yt_dlp
from music_cog.helpers import GUILD_ID, make_song

from cogs.music_lib import filters
from cogs.music_lib.music_store import MusicStore
from cogs.music_lib.youtube import YouTubeManager

NORMALIZE = "loudnorm=I=-16:TP=-1.5:LRA=11"


@pytest.mark.parametrize("pasted,expected", [("b", ["b", "c", "a"]), ("z", ["z", "a", "b", "c"])])
@pytest.mark.asyncio
async def test_a_video_link_inside_a_list_starts_with_that_video(
    ctx, monkeypatch: pytest.MonkeyPatch, tmp_path, pasted: str, expected: list
) -> None:
    class FakeDL:
        def __init__(self, opts: Any) -> None:
            pass

        def __enter__(self) -> "FakeDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict:
            return {"entries": [{"url": f"https://youtu.be/{i}", "id": i, "title": i} for i in "abc"]}

    async def download_audio(url: str, folder: str, context: Any) -> tuple:
        return {"video_id": url.rsplit("=", 1)[-1].rsplit("/", 1)[-1]}, None

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeDL)
    manager = YouTubeManager()
    monkeypatch.setattr(manager, "download_audio", download_audio)

    infos, error = await manager.download_playlist(
        f"https://www.youtube.com/watch?v={pasted}&list=PL1", str(tmp_path), ctx
    )

    assert error is None
    assert [info["video_id"] for info in infos] == expected


def test_normalisation_follows_the_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filters, "NORMALIZE_CHAIN", NORMALIZE)
    assert filters.filter_chain("off", True) == NORMALIZE
    assert filters.filter_chain("off", False) is None
    assert filters.filter_chain("bassboost", True) == f"bass=g=8,{NORMALIZE}"


def test_an_older_settings_database_gets_the_new_column(tmp_path) -> None:
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE guild_settings (guild_id INTEGER PRIMARY KEY, dj_role_id INTEGER, vote_ratio REAL NOT NULL DEFAULT 0.5,"
        " stay_247 INTEGER NOT NULL DEFAULT 0, stay_channel_id INTEGER, default_volume INTEGER NOT NULL DEFAULT 100,"
        " request_channel_id INTEGER, request_message_id INTEGER, stage_announce INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute("INSERT INTO guild_settings (guild_id, default_volume) VALUES (1, 55)")
    connection.commit()
    connection.close()

    store = MusicStore(path)
    settings = store.get_settings(1)
    assert settings.default_volume == 55 and settings.normalize
    assert store.update_settings(1, normalize=False).normalize is False
    assert not MusicStore(path).get_settings(1).normalize


def test_the_chart_counts_only_public_plays_of_visible_members(monkeypatch: pytest.MonkeyPatch) -> None:
    from llm.tools import activity_tools

    monkeypatch.setattr(activity_tools, "heard_by_everyone", lambda channel: channel != "private")
    guild = SimpleNamespace(get_channel=lambda channel_id: "private" if channel_id == 9 else "public")
    rows = [
        ("a", "A", 1, 0, 5, 5),
        ("a", "A", 2, 1, 5, 5),
        ("b", "B", 1, 0, 9, 5),     # asked for in a private channel
        ("c", "C", 3, 0, 5, 5),     # asked for by someone hidden
        ("d", "D", 1, 0, 5, None),  # logged before channels were recorded
    ]

    assert activity_tools.rank_public_plays(rows, guild, {3}, None, 10) == [("a", "A", 2, 1)]


@pytest.mark.asyncio
async def test_music_top_shows_nothing_when_the_hidden_list_cannot_be_read(cog, guild, monkeypatch) -> None:
    from cogs.music_lib.commands.player_group import MusicGroup
    from llm.tools import user_stats

    cog._taste_store.add_play_event(GUILD_ID, "v1", "one", 1, False, text_channel_id=5, voice_channel_id=5)
    monkeypatch.setattr(user_stats, "hidden_member_ids", lambda *a, **k: None)
    group = MusicGroup(SimpleNamespace(get_cog=lambda name: cog if name == "YTMusic" else None))
    failed: list = []

    async def fail(interaction: Any, text: str) -> None:
        failed.append(text)

    async def defer(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(group, "fail", fail)
    interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=defer))

    await group.top.callback(group, interaction)

    assert failed == ["top_unavailable"]
