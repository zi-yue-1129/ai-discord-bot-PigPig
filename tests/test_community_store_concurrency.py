"""Reads of the community database do not wait for writes, and never bring back a lost file (#384)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from cogs.community_lib.store import CommunityStore

GUILD_ID = 42

READS = {
    "get_settings": lambda store: store.get_settings(GUILD_ID),
    "get_settings_existing": lambda store: store.get_settings(GUILD_ID, create=False),
    "read_settings": lambda store: store.read_settings(GUILD_ID),
    "guilds_with_daily_jobs": lambda store: store.guilds_with_daily_jobs(),
    "guilds_with_playing": lambda store: store.guilds_with_playing(),
    "last_playing_post": lambda store: store.last_playing_post(GUILD_ID, "g"),
    "count_playing_posts": lambda store: store.count_playing_posts(GUILD_ID, 0),
    "playing_post": lambda store: store.playing_post(1),
    "open_claims": lambda store: store.open_claims(GUILD_ID),
    "post_of_temp_voice": lambda store: store.post_of_temp_voice(1),
    "playing_rooms": lambda store: store.playing_rooms(),
    "temp_voice_for_post": lambda store: store.temp_voice_for_post(1),
    "temp_voice_rooms": lambda store: store.temp_voice_rooms(),
    "is_temp_voice": lambda store: store.is_temp_voice(1),
    "get_birthday": lambda store: store.get_birthday(GUILD_ID, 1),
    "read_birthday": lambda store: store.read_birthday(GUILD_ID, 1),
    "birthdays": lambda store: store.birthdays(GUILD_ID),
    "birthday_proposals_blocked": lambda store: store.birthday_proposals_blocked(GUILD_ID, 1),
    "has_run": lambda store: store.has_run(GUILD_ID, "birthday", "x"),
    "optouts": lambda store: store.optouts(GUILD_ID),
    "read_optouts": lambda store: store.read_optouts(GUILD_ID),
    "was_checked": lambda store: store.was_checked(GUILD_ID, 1),
    "game_counts": lambda store: store.game_counts(GUILD_ID, 1),
    "achievements": lambda store: store.achievements(GUILD_ID, 1),
    "titles_of": lambda store: store.titles_of(GUILD_ID, 1),
    "count_quotes_since": lambda store: store.count_quotes_since(GUILD_ID, 0),
    "read_quotes": lambda store: store.read_quotes(GUILD_ID),
    "game_points": lambda store: store.game_points(GUILD_ID),
    "due_birthday_roles": lambda store: store.due_birthday_roles(0),
}
EVERY_READ = pytest.mark.parametrize("read", READS.values(), ids=READS.keys())


@pytest.fixture
def store(tmp_path: Path) -> CommunityStore:
    store = CommunityStore(tmp_path / "community.db")
    store.set_optout(GUILD_ID, 7, True)
    return store


@pytest.fixture
def waiting_write(store: CommunityStore) -> Iterator[Callable[[CommunityStore], None]]:
    """Another connection writes; the returned function starts a write that has to wait for it."""
    other = sqlite3.connect(store.path)
    other.execute("BEGIN IMMEDIATE")
    threads = []

    def start(through: CommunityStore) -> None:
        thread = threading.Thread(target=through.set_birthday, args=(GUILD_ID, 1, 2, 3), kwargs={"create": False})
        thread.start()
        threads.append(thread)
        time.sleep(0.2)
        assert thread.is_alive()

    yield start
    other.rollback()
    other.close()
    for thread in threads:
        thread.join(15)


def _quickly(read: Callable[[], Any]) -> Any:
    started = time.monotonic()
    result = read()
    assert time.monotonic() - started < 1.0
    return result


def test_no_read_waits_behind_a_write_that_waits_for_the_database(store: CommunityStore, waiting_write: Any) -> None:
    waiting_write(store)
    for read in READS.values():
        _quickly(lambda: read(store))
    assert store.optouts(GUILD_ID) == {7}


def test_the_first_read_of_a_new_store_does_not_wait_either(store: CommunityStore, waiting_write: Any) -> None:
    fresh = CommunityStore(store.path)  # e.g. a reloaded cog, whose first use checks the tables
    waiting_write(fresh)
    assert _quickly(lambda: fresh.optouts(GUILD_ID)) == {7}


@EVERY_READ
def test_no_read_brings_back_a_lost_database(store: CommunityStore, read: Callable[[CommunityStore], Any]) -> None:
    store.path.unlink()
    with pytest.raises(sqlite3.Error):
        read(store)
    assert not store.path.exists()


@pytest.mark.parametrize("create", [True, False])
def test_no_write_brings_back_a_lost_database(store: CommunityStore, create: bool) -> None:
    store.path.unlink()
    with pytest.raises(sqlite3.Error):
        store.set_birthday(GUILD_ID, 1, 2, 3, create=create)
    assert not store.path.exists()


def test_a_new_store_creates_the_file_only_when_asked_to(tmp_path: Path) -> None:
    path = tmp_path / "new" / "community.db"
    with pytest.raises(sqlite3.Error):
        CommunityStore(path).get_settings(GUILD_ID, create=False)
    with pytest.raises(sqlite3.Error):
        CommunityStore(path).set_birthday(GUILD_ID, 1, 2, 3, create=False)
    with pytest.raises(sqlite3.Error):
        CommunityStore(path).read_optouts(GUILD_ID)
    assert not path.parent.exists()
    assert CommunityStore(path).get_settings(GUILD_ID).guild_id == GUILD_ID and path.exists()
