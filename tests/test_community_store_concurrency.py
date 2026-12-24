"""Reads of the community database do not wait for writes, and never bring back a lost file (#384)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from addons.backup import _copy_database, find_databases
from cogs.community_lib import store as store_module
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


# ------------------------------------------------------------------ WAL
def _mode(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connection.close()


def test_an_existing_database_is_switched_to_wal_and_keeps_its_data(tmp_path: Path) -> None:
    path = tmp_path / "community.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE optouts (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))")
    connection.execute("INSERT INTO optouts VALUES (?, 7)", (GUILD_ID,))
    connection.commit()
    connection.close()
    assert _mode(path) == "delete"

    assert CommunityStore(path).optouts(GUILD_ID) == {7}
    assert _mode(path) == "wal" and CommunityStore(path).read_optouts(GUILD_ID) == {7}


@EVERY_READ
def test_a_read_does_not_wait_for_a_write_that_holds_the_database(
    store: CommunityStore, read: Callable[[CommunityStore], Any]
) -> None:
    other = sqlite3.connect(store.path)
    try:
        other.execute("BEGIN EXCLUSIVE")  # with a rollback journal nobody could read now
        other.execute("INSERT INTO optouts VALUES (?, 8)", (GUILD_ID,))
        _quickly(lambda: read(store))
        assert store.read_optouts(GUILD_ID) == {7}  # what was committed last
    finally:
        other.rollback()
        other.close()


def test_a_write_does_not_wait_for_a_long_read(store: CommunityStore) -> None:
    other = sqlite3.connect(store.path)
    try:
        other.execute("BEGIN")
        assert other.execute("SELECT user_id FROM optouts").fetchall() == [(7,)]
        _quickly(lambda: store.set_optout(GUILD_ID, 8, True))
        assert store.read_optouts(GUILD_ID) == {7, 8}
    finally:
        other.close()


def test_the_store_works_where_the_file_cannot_be_switched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "community.db"
    CommunityStore(path).set_optout(GUILD_ID, 7, True)
    other = sqlite3.connect(path)
    assert other.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
    monkeypatch.setattr(store_module, "WAL_SWITCH_TIMEOUT", 0.05)
    other.execute("BEGIN")
    other.execute("SELECT * FROM optouts").fetchall()  # an open read keeps the mode from being changed
    store = CommunityStore(path)
    try:
        assert store.read_optouts(GUILD_ID) == store.optouts(GUILD_ID) == {7}
    finally:
        other.close()
    store.set_optout(GUILD_ID, 8, True)
    assert store.optouts(GUILD_ID) == {7, 8} and _mode(path) == "delete"


def test_an_opt_out_left_in_the_log_by_a_crash_is_still_read(store: CommunityStore) -> None:
    crash = (
        "import os, sqlite3, sys\n"
        "connection = sqlite3.connect(sys.argv[1])\n"
        f"connection.execute('INSERT INTO optouts VALUES ({GUILD_ID}, 8)')\n"
        "connection.commit()\n"
        "os._exit(1)\n"  # without closing: the row is only in the -wal file
    )
    subprocess.run([sys.executable, "-c", crash, str(store.path)], check=False)
    assert Path(f"{store.path}-wal").stat().st_size > 0
    assert CommunityStore(store.path).read_optouts(GUILD_ID) == {7, 8}


def test_a_leftover_log_does_not_bring_a_lost_database_back(store: CommunityStore) -> None:
    store.optouts(GUILD_ID)  # a read-only connection closed last leaves its -wal and -shm files
    assert Path(f"{store.path}-wal").exists()
    store.path.unlink()
    for lost in (store, CommunityStore(store.path)):
        with pytest.raises(sqlite3.Error):
            lost.read_optouts(GUILD_ID)
        with pytest.raises(sqlite3.Error):
            lost.set_birthday(GUILD_ID, 1, 2, 3, create=False)
    assert not store.path.exists()


def test_a_backup_during_writes_is_complete_on_its_own(store: CommunityStore, tmp_path: Path) -> None:
    reader, writer = sqlite3.connect(store.path), sqlite3.connect(store.path)
    copy = tmp_path / "backup" / "community.db"
    try:
        reader.execute("SELECT * FROM optouts").fetchall()  # an open connection: the log is not folded back
        store.set_optout(GUILD_ID, 8, True)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO optouts VALUES (?, 9)", (GUILD_ID,))
        # The committed opt-out is only in the log: copying the database file alone would lose it.
        alone = tmp_path / "alone.db"
        alone.write_bytes(store.path.read_bytes())
        assert CommunityStore(alone).read_optouts(GUILD_ID) == {7}

        assert find_databases(tmp_path, tmp_path / "backup") == sorted([alone, store.path])
        _copy_database(store.path, copy)
    finally:
        writer.rollback()
        writer.close()
        reader.close()
    assert [p.name for p in copy.parent.iterdir()] == ["community.db"]
    assert CommunityStore(copy).read_optouts(GUILD_ID) == {7, 8}


def test_many_threads_read_and_write_without_an_error(store: CommunityStore) -> None:
    def work(index: int) -> None:
        for step in range(15):
            store.set_optout(GUILD_ID, 100 + index * 100 + step, True)
            assert 100 + index * 100 + step in store.optouts(GUILD_ID)

    with ThreadPoolExecutor(8) as pool:
        for done in [pool.submit(work, index) for index in range(8)]:
            done.result()
    assert len(store.read_optouts(GUILD_ID)) == 1 + 8 * 15
