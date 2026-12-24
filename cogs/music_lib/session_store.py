"""The players as they were, kept on disk so a restart can pick them up again."""

from __future__ import annotations

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple, Union

from addons.logging import get_logger

log = get_logger(server_id="system", source=__name__)

# Stream URLs and file paths are left out: the first expire, the second are fetched again.
_SONG_KEYS = ("url", "title", "duration", "video_id", "author", "views", "thumbnail", "is_live",
              "added_by", "user_avatar")


def dump_song(song: Dict[str, Any]) -> Dict[str, Any]:
    """Reduces a queue entry to what can be saved."""
    data = {key: song[key] for key in _SONG_KEYS if song.get(key) is not None}
    requester = song.get("requester")
    if requester is not None:
        data["requester_id"] = getattr(requester, "id", None)
        data["requester_name"] = str(getattr(requester, "display_name", None) or getattr(requester, "name", ""))
    return data


def load_song(data: Dict[str, Any], guild: Any) -> Dict[str, Any]:
    """Rebuilds a queue entry saved by :func:`dump_song`."""
    song = dict(data)
    requester_id = song.pop("requester_id", None)
    name = song.pop("requester_name", "")
    member = guild.get_member(requester_id) if requester_id else None
    song["requester"] = member or SimpleNamespace(id=requester_id, name=name, display_name=name)
    song.setdefault("user_avatar", None)
    # Left out when unknown (private or deleted playlist entries).
    song["title"] = song.get("title") or song.get("url") or ""
    song["author"] = song.get("author") or ""
    song["duration"] = song.get("duration") or 0
    song["file_path"] = None
    return song


class SessionStore:
    """One saved player per guild in a SQLite file. Problems are logged, never raised:
    music keeps playing when the disk does not cooperate.

    Writes run on one background thread, so a slow disk never stalls the bot and a
    delete can never be overtaken by an earlier save.
    """

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="music-sessions")

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS sessions "
                "(guild_id INTEGER PRIMARY KEY, saved_at REAL NOT NULL, snapshot TEXT NOT NULL)"
            )
            with connection:
                yield connection
        finally:
            connection.close()

    def save(self, guild_id: int, snapshot: Dict[str, Any]) -> None:
        self._writer.submit(self._save, guild_id, json.dumps(snapshot, default=str), time.time())

    def delete(self, guild_id: int) -> None:
        self._writer.submit(self._delete, guild_id)

    def load_all(self) -> List[Tuple[int, Dict[str, Any], float]]:
        """Returns ``(guild_id, snapshot, saved_at)`` for every saved player."""
        return self._writer.submit(self._load_all).result()

    def flush(self) -> None:
        """Waits until everything handed over so far is on disk."""
        self._writer.submit(lambda: None).result()

    def _save(self, guild_id: int, snapshot: str, saved_at: float) -> None:
        try:
            with self._session() as connection:
                connection.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)", (guild_id, saved_at, snapshot))
        except (sqlite3.Error, OSError):
            log.error("Could not save the music player of guild %s", guild_id, exc_info=True)

    def _delete(self, guild_id: int) -> None:
        if not self.path.exists():
            return
        try:
            with self._session() as connection:
                connection.execute("DELETE FROM sessions WHERE guild_id = ?", (guild_id,))
        except (sqlite3.Error, OSError):
            log.error("Could not forget the music player of guild %s", guild_id, exc_info=True)

    def _load_all(self) -> List[Tuple[int, Dict[str, Any], float]]:
        if not self.path.exists():
            return []
        try:
            with self._session() as connection:
                rows = connection.execute("SELECT guild_id, snapshot, saved_at FROM sessions").fetchall()
            return [(guild_id, json.loads(text), saved_at) for guild_id, text, saved_at in rows]
        except (sqlite3.Error, OSError, ValueError):
            log.error("Could not read the saved music players", exc_info=True)
            return []
