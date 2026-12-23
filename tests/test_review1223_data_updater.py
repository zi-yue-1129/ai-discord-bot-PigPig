"""A failed update must restore the code and never touch data/, logs/, configs/ or the backups."""
import json
import os
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from addons.update import manager as manager_module
from addons.update import security
from addons.update.manager import UpdateManager
from cogs.community_lib.store import CommunityStore

PROTECTED = ["configs/", ".env", ".git/", ".gitignore", "data/", "logs/"]


def _write(path: str, text: str) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


def _tree(*tops: str) -> dict:
    return {
        str(p): p.read_text(encoding="utf-8")
        for top in tops for p in sorted(Path(top).rglob("*"))
        if p.is_file() and "backup_" not in str(p) and "update_logs" not in str(p) and "logs/Bot" not in str(p)
    }


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A normal install: no settings.json and no .env (as in Docker)."""
    monkeypatch.chdir(tmp_path)
    for name in ("bot.py", "main.py", "requirements.txt", "cogs/a.py", "cogs/temp_tool.py", "cogs/removed.py"):
        _write(name, "old")
    _write("data/memory/procedural.db", "live db")
    _write("data/backups/nightly/20260101_040000/manifest.json", "{}")
    _write("logs/1/info.jsonl", "log")
    _write("configs/base.yaml", "config")
    _write(".git/HEAD", "ref")
    _write("qdrant_storage/collection", "vectors")
    monkeypatch.setattr(manager_module.func, "report_error", AsyncMock())
    monkeypatch.setattr(manager_module.asyncio, "sleep", AsyncMock())
    return tmp_path


def _manager(download=None, protected=PROTECTED) -> UpdateManager:
    manager = UpdateManager.__new__(UpdateManager)
    manager.logger = manager_module.log
    manager.config = {"security": {"backup_enabled": True, "max_backups": 5, "protected_files": protected}}
    manager.backup_manager = security.BackupManager()
    manager.config_protector = security.ConfigProtector()
    manager.status_tracker = manager_module.UpdateStatusTracker()
    manager.update_logger = manager_module.UpdateLogger()
    manager.notifier = AsyncMock()
    manager.restart_manager = SimpleNamespace(execute_restart=AsyncMock())
    manager.downloader = SimpleNamespace(
        download_update=download or AsyncMock(return_value="release.zip"), cleanup_downloads=lambda **_: None
    )
    manager.check_for_updates = AsyncMock(return_value={
        "update_available": True, "current_version": "v1", "latest_version": "v2", "download_url": "x"
    })
    manager._update_lock = manager_module.asyncio.Lock()
    return manager


def _release() -> None:
    with zipfile.ZipFile("release.zip", "w") as zf:
        for name in ("bot.py", "main.py", "requirements.txt", "cogs/a.py", "cogs/temp_tool.py", "data/story/.gitkeep"):
            zf.writestr(f"ai-discord-bot-PigPig-2/{name}", "new")


@pytest.mark.asyncio
async def test_update_succeeds_on_a_normal_install(install):
    _release()
    before = _tree("data", "logs", "configs", ".git", "qdrant_storage")
    result = await _manager().execute_update()

    assert result["success"], result
    assert Path("cogs/a.py").read_text() == "new"
    assert not Path("cogs/removed.py").exists()
    assert _tree("data", "logs", "configs", ".git", "qdrant_storage") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [PROTECTED, [".gitignore"]])
async def test_failed_install_restores_the_code_and_keeps_the_data(install, protected):
    _release()
    before = _tree("data", "logs", "configs", ".git", "qdrant_storage", "cogs")
    manager = _manager(protected=protected)
    manager._verify_installation = lambda: False

    result = await manager.execute_update()

    assert not result["success"]
    assert _tree("data", "logs", "configs", ".git", "qdrant_storage", "cogs") == before
    assert Path("bot.py").read_text() == "old"
    assert Path("data/backups", result["backup_id"], "backup_info.json").exists()
    assert not list(Path(".").glob("*.restore_*"))


@pytest.mark.asyncio
async def test_failed_download_changes_nothing(install):
    before = _tree("data", "logs", "configs", ".git", "qdrant_storage", "cogs")
    result = await _manager(download=AsyncMock(side_effect=OSError("offline"))).execute_update()
    assert not result["success"]
    assert _tree("data", "logs", "configs", ".git", "qdrant_storage", "cogs") == before


@pytest.mark.asyncio
async def test_nothing_is_touched_when_the_code_backup_fails(install, monkeypatch):
    _release()
    before = _tree("data", "cogs")
    manager = _manager()
    monkeypatch.setattr(manager.backup_manager, "add_items_to_backup", lambda *_: (_ for _ in ()).throw(OSError("full")))
    result = await manager.execute_update()
    assert not result["success"]
    assert _tree("data", "cogs") == before


@pytest.mark.asyncio
async def test_failed_restore_keeps_the_current_item_and_is_reported(install, monkeypatch):
    backups = security.BackupManager()
    backup_id = backups.create_backup([])
    backups.add_items_to_backup(backup_id, ["cogs"])
    monkeypatch.setattr(security.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))

    assert backups.rollback_to_backup(backup_id) is False
    assert Path("cogs/a.py").read_text() == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["data/", "./data", "data/backups", "logs/", "configs/", ".git/", "."])
async def test_rollback_ignores_user_data_listed_in_a_backup(install, item):
    backups = security.BackupManager()
    backup_id = backups.create_backup([])
    root = Path("data/backups", backup_id)
    (root / item).mkdir(parents=True, exist_ok=True)
    info = json.loads((root / "backup_info.json").read_text(encoding="utf-8"))
    info["backed_up_items"] = [f"dir:{item}"]
    (root / "backup_info.json").write_text(json.dumps(info), encoding="utf-8")
    before = _tree(".")

    backups.rollback_to_backup(backup_id)

    assert _tree(".") == before and os.path.isdir(root)


@pytest.mark.asyncio
async def test_rollback_staging_cannot_delete_a_backup_directory(install: Path) -> None:
    """A pre-existing staging name may itself contain the only backup."""
    backups = security.BackupManager("cogs.restore_new/backups")
    backup_id = backups.create_backup([])
    backups.add_items_to_backup(backup_id, ["cogs"])
    _write("cogs/a.py", "updated")

    assert backups.rollback_to_backup(backup_id)
    assert Path("cogs/a.py").read_text() == "old"
    assert Path(backups.backup_dir, backup_id, "cogs/a.py").read_text() == "old"


@pytest.mark.asyncio
async def test_rollback_does_not_follow_an_alias_into_data(install: Path) -> None:
    """An old manifest can name a path through a symlink to live data."""
    backups = security.BackupManager()
    backup_id = backups.create_backup([])
    root = Path(backups.backup_dir, backup_id)
    Path("alias").symlink_to("data", target_is_directory=True)
    _write(str(root / "alias/memory/procedural.db"), "stale")
    info_path = root / "backup_info.json"
    info = json.loads(info_path.read_text())
    info["backed_up_items"] = ["dir:alias/memory"]
    info_path.write_text(json.dumps(info))

    assert backups.rollback_to_backup(backup_id)
    assert Path("data/memory/procedural.db").read_text() == "live db"


@pytest.mark.asyncio
async def test_install_keeps_a_custom_backup_directory(install: Path) -> None:
    """An archive must never replace a top-level ancestor of its backup."""
    _release()
    manager = _manager(protected=[])
    manager.backup_manager = security.BackupManager("cogs/backups")
    result = await manager.execute_update()

    assert result["success"], result
    assert Path("cogs/a.py").read_text() == "old"
    assert Path("cogs/backups", result["backup_id"], "backup_info.json").exists()


@pytest.mark.asyncio
async def test_failed_update_removes_new_release_items(install: Path) -> None:
    """Rollback restores the previous release including the absence of new files."""
    _release()
    with zipfile.ZipFile("release.zip", "a") as archive:
        archive.writestr("ai-discord-bot-PigPig-2/new_module.py", "new")
    manager = _manager()
    manager._verify_installation = lambda: False

    result = await manager.execute_update()

    assert not result["success"]
    assert not Path("new_module.py").exists()
    assert Path("cogs/a.py").read_text() == "old"


@pytest.mark.asyncio
async def test_missing_code_in_backup_is_a_failed_rollback(install: Path) -> None:
    """A missing manifest entry cannot be reported as a successful recovery."""
    backups = security.BackupManager()
    backup_id = backups.create_backup([])
    backups.add_items_to_backup(backup_id, ["bot.py"])
    Path(backups.backup_dir, backup_id, "bot.py").unlink()

    assert backups.rollback_to_backup(backup_id) is False
    assert Path("bot.py").read_text() == "old"


@pytest.mark.asyncio
async def test_rollback_preserves_optouts_committed_to_wal(install: Path) -> None:
    """A legacy main-file backup cannot overwrite current community opt-outs."""
    community = CommunityStore(Path("data/community.db"))
    community.set_optout(42, 1, True)
    backups = security.BackupManager()
    with closing(sqlite3.connect(community.path, timeout=10)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("INSERT INTO optouts (guild_id, user_id) VALUES (42, 2)")
        connection.commit()
        assert Path("data/community.db-wal").stat().st_size > 0
        backup_id = backups.create_backup(["data/community.db"])
        community.set_optout(42, 3, True)

    saved_db = Path(backups.backup_dir, backup_id, "data/community.db")
    with closing(sqlite3.connect(saved_db, timeout=10)) as snapshot:
        saved_optouts = {row[0] for row in snapshot.execute("SELECT user_id FROM optouts WHERE guild_id = 42")}
        assert 1 in saved_optouts and 3 not in saved_optouts
    assert community.read_optouts(42) == {1, 2, 3}
    assert backups.rollback_to_backup(backup_id)
    assert community.read_optouts(42) == {1, 2, 3}
