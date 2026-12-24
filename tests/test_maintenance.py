"""Log compression/retention, database backups and the log writer surviving failures."""
import gzip
from pathlib import Path
import logging
import sqlite3
import time
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest

from addons import logging as bot_logging
from addons.backup import BackupConfig, QdrantTarget, create_backup, rotate
from addons.log_maintenance import iter_log_lines, run_log_maintenance


def _log(base, day, name, text="a\n"):
    path = base / "1" / day / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _config(base, **rotation):
    return {
        "log_base_path": str(base),
        "rotation": {"compress": True, "retention_days": 30, **rotation},
        "per_level_retention": {"ERROR": 900},
    }


def test_old_logs_are_compressed_and_nothing_deleted_by_default(tmp_path):
    old = _log(tmp_path, "20250101", "info.jsonl")
    recent = _log(tmp_path, "20260109", "info.jsonl")
    other = _log(tmp_path, "20250101", "notes.txt")

    counts = run_log_maintenance(_config(tmp_path), today=date(2026, 1, 10))

    assert counts == {"compressed": 1, "deleted": 0, "failed": 0}
    assert not old.exists() and recent.exists() and other.exists()
    assert list(iter_log_lines(old)) == ["a\n"]


def test_late_records_are_appended_to_the_archive(tmp_path):
    path = _log(tmp_path, "20250101", "info.jsonl", "a\n")
    run_log_maintenance(_config(tmp_path), today=date(2026, 1, 10))
    path.write_text("b\n", encoding="utf-8")
    assert list(iter_log_lines(path)) == ["a\n", "b\n"]
    run_log_maintenance(_config(tmp_path), today=date(2026, 1, 10))
    assert gzip.decompress(path.with_name("info.jsonl.gz").read_bytes()) == b"a\nb\n"


def test_expired_logs_are_deleted_per_level_when_enabled(tmp_path):
    info = _log(tmp_path, "20250101", "info.jsonl")
    error = _log(tmp_path, "20250101", "error.jsonl")

    run_log_maintenance(_config(tmp_path, delete_expired=True), today=date(2026, 1, 10))

    assert not info.exists() and not info.with_name("info.jsonl.gz").exists()
    assert error.with_name("error.jsonl.gz").exists()


def _database(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (value,))
    conn.commit()
    return conn


def _qdrant(fail=False):
    deleted = []

    def handle(request):
        if fail:
            return httpx.Response(500)
        if request.method == "POST":
            return httpx.Response(200, json={"result": {"name": "c-1.snapshot"}})
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200, json={"result": True})
        return httpx.Response(200, content=b"snapshot")

    return httpx.Client(transport=httpx.MockTransport(handle)), deleted


def test_backup_copies_open_databases_and_the_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    live = _database(tmp_path / "data" / "memory" / "a.db", "kept")
    (tmp_path / "data" / "not.db").write_text("plain text", encoding="utf-8")
    client, deleted = _qdrant()
    config = BackupConfig(dir="data/backups/nightly")

    manifest = create_backup(
        config, qdrant=QdrantTarget("http://q", "c"), client=client, now=datetime(2026, 1, 1, 4)
    )
    live.close()

    saved = tmp_path / "data" / "backups" / "nightly" / "20260101_040000"
    assert manifest["databases"] == ["data/memory/a.db"] and manifest["errors"] == []
    assert sqlite3.connect(saved / "data/memory/a.db").execute("SELECT v FROM t").fetchall() == [("kept",)]
    assert (saved / "c-1.snapshot").read_bytes() == b"snapshot"
    assert deleted == ["/collections/c/snapshots/c-1.snapshot"]


def test_rotation_never_removes_the_last_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _database(tmp_path / "data" / "a.db", "x").close()
    config = BackupConfig(dir=str(tmp_path / "out"), keep=2)
    target = QdrantTarget("http://q", "c")

    create_backup(config, qdrant=target, client=_qdrant()[0], now=datetime(2026, 1, 1))
    for day in (2, 3, 4):
        manifest = create_backup(config, qdrant=target, client=_qdrant(fail=True)[0], now=datetime(2026, 1, day))
        assert manifest["errors"]

    names = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert names == ["20260101_000000", "20260103_000000", "20260104_000000"]
    assert rotate(tmp_path / "out", 2) == []


def test_third_party_debug_records_are_not_logged():
    bot_logging.configure_std_logging()
    assert not logging.getLogger("openai._base_client").isEnabledFor(logging.INFO)
    assert logging.getLogger("cogs.memory.x").isEnabledFor(logging.DEBUG)


def test_writer_survives_an_unwritable_log_directory(tmp_path, monkeypatch):
    blocker = tmp_path / "logs"
    blocker.write_text("a file where the directory should be")
    monkeypatch.setitem(bot_logging.CONFIG, "log_base_path", str(blocker))
    monkeypatch.setitem(bot_logging.CONFIG, "async", {"batch_size": 10, "flush_interval": 0.05})
    writer = bot_logging.BackgroundWriter()
    try:
        writer.enqueue("1", "INFO", "{}", "2026-01-01T00:00:00Z")
        time.sleep(1.8)
        assert writer._thread.is_alive()
        blocker.unlink()
        writer.enqueue("1", "INFO", '{"ok":1}', "2026-01-01T00:00:00Z")
        deadline = time.time() + 5
        written = blocker / "1" / "20260101" / "info.jsonl"
        while not written.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert written.read_text() == '{"ok":1}\n'
    finally:
        writer.stop()


def test_backup_name_uses_owner_timezone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new backup uses the same calendar as the owner's nightly job."""
    from datetime import timezone, tzinfo

    instant = datetime(2026, 1, 1, 20, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            """Return a UTC host time or the requested zone."""
            return instant.replace(tzinfo=None) if tz is None else instant.astimezone(tz)

    monkeypatch.setitem(create_backup.__globals__, "datetime", Frozen)
    monkeypatch.chdir(tmp_path)
    _database(Path("data/a.db"), "x").close()
    manifest = create_backup(BackupConfig(dir="backups", qdrant=False))
    assert manifest["name"] == "20260102_040000"
