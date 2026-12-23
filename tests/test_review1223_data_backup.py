"""Nightly backups are verified, and rotation keeps the last good copy of every database."""
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from addons.backup import BackupConfig, create_backup, rotate


def _database(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("x" * 500,)] * 200)
    conn.commit()
    conn.close()


def _setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    _database(tmp_path / "data" / "good.db")
    _database(tmp_path / "data" / "victim.db")
    return BackupConfig(dir=str(tmp_path / "out"), keep=2)


def _names(tmp_path):
    return sorted(p.name[:8] for p in (tmp_path / "out").iterdir())


def test_a_damaged_database_is_an_error_and_its_last_good_copy_stays(tmp_path, monkeypatch):
    config = _setup(tmp_path, monkeypatch)
    create_backup(config, now=datetime(2026, 1, 1))
    victim = tmp_path / "data" / "victim.db"
    raw = bytearray(victim.read_bytes())
    raw[4096 * 3:4096 * 6] = b"\xff" * 4096 * 3
    victim.write_bytes(raw)

    for day in range(2, 7):
        manifest = create_backup(config, now=datetime(2026, 1, day))
        assert manifest["databases"] == ["data/good.db"]
        assert "victim.db" in manifest["errors"][0]

    assert _names(tmp_path) == ["20260101", "20260105", "20260106"]


def test_a_missing_database_is_reported_and_its_last_copy_stays(tmp_path, monkeypatch):
    config = _setup(tmp_path, monkeypatch)
    create_backup(config, now=datetime(2026, 1, 1))
    (tmp_path / "data" / "victim.db").write_bytes(b"")

    assert "data/victim.db" in create_backup(config, now=datetime(2026, 1, 2))["errors"][0]
    for day in range(3, 7):
        create_backup(config, now=datetime(2026, 1, day))

    assert _names(tmp_path) == ["20260101", "20260105", "20260106"]


def test_healthy_backups_still_rotate(tmp_path, monkeypatch):
    config = _setup(tmp_path, monkeypatch)
    for day in range(1, 6):
        assert create_backup(config, now=datetime(2026, 1, day))["errors"] == []
    assert _names(tmp_path) == ["20260104", "20260105"]


def test_a_missing_configured_database_is_reported_on_the_first_night(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured path is expected even before a first successful backup."""
    config = _setup(tmp_path, monkeypatch)
    missing = tmp_path / "data" / "configured.db"
    manifest = create_backup(config, extra_databases=[str(missing)], now=datetime(2026, 1, 1))

    assert any("configured.db" in error for error in manifest["errors"])


def test_a_missing_database_is_reported_every_night(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete backup cannot erase knowledge of a previously backed-up database."""
    config = _setup(tmp_path, monkeypatch)
    create_backup(config, now=datetime(2026, 1, 1))
    (tmp_path / "data" / "victim.db").unlink()

    for day in range(2, 7):
        manifest = create_backup(config, now=datetime(2026, 1, day))
        assert any("victim.db" in error for error in manifest["errors"])

    assert _names(tmp_path) == ["20260101", "20260105", "20260106"]


def test_rotation_preserves_backups_if_a_manifest_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rotation cannot determine which recovery copies are safe to remove."""
    config = _setup(tmp_path, monkeypatch)
    for day in range(1, 4):
        create_backup(config, now=datetime(2026, 1, day))
    oldest = tmp_path / "out" / "20260102_000000"
    (oldest / "manifest.json").write_text("{broken", encoding="utf-8")

    with pytest.raises(ValueError):
        rotate(tmp_path / "out", keep=1)
    assert oldest.is_dir()
    assert _names(tmp_path) == ["20260102", "20260103"]

    manifest = create_backup(config, now=datetime(2026, 1, 4))
    assert manifest["databases"] == ["data/good.db", "data/victim.db"]
    assert any("manifest" in error for error in manifest["errors"])
    assert _names(tmp_path) == ["20260102", "20260103", "20260104"]
