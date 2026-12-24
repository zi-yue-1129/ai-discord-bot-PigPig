"""Nightly copies of the SQLite databases and the Qdrant memory collection, with rotation."""

import json
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

import httpx

from addons.logging import get_logger
from cogs.community_lib.dates import configured_timezone

log = get_logger(server_id="Bot", source=__name__)

# Names of finished backups; nothing else in the backup directory is ever deleted.
_STAMP = re.compile(r"^\d{8}_\d{6}$")
_PARTIAL = re.compile(r"^\d{8}_\d{6}\.partial$")
_SQLITE_HEADER = b"SQLite format 3\x00"
_MANIFEST = "manifest.json"


@dataclass(frozen=True)
class BackupConfig:
    """The ``backup`` section of the base config."""

    enabled: bool = True
    hour: int = 4
    keep: int = 7
    dir: str = "data/backups/nightly"
    qdrant: bool = True

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "BackupConfig":
        """Builds the config, keeping the default for every missing or unusable value."""
        data = data or {}
        default = cls()

        def number(key: str, low: int, high: int) -> int:
            value = data.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
                return value
            return getattr(default, key)

        return cls(
            enabled=data.get("enabled", True) is not False,
            hour=number("hour", 0, 23),
            keep=number("keep", 1, 365),
            dir=str(data.get("dir") or default.dir),
            qdrant=data.get("qdrant", True) is not False,
        )


@dataclass(frozen=True)
class QdrantTarget:
    """The collection to snapshot."""

    url: str
    collection: str
    api_key: Optional[str] = None


def find_databases(data_dir: Path, exclude: Path, extra: Sequence[str] = ()) -> List[Path]:
    """Lists the SQLite databases under ``data_dir`` plus the ``extra`` paths.

    Args:
        data_dir: Searched recursively.
        exclude: A directory to leave out (where backups are kept).
        extra: Configured database paths that may live elsewhere.
    """
    excluded = exclude.resolve()
    found: Dict[Path, Path] = {}
    candidates = [p for p in data_dir.rglob("*") if p.suffix in (".db", ".sqlite", ".sqlite3")]
    for path in candidates + [Path(p) for p in extra if p]:
        if not path.is_file():
            continue
        real = path.resolve()
        # The updater's own copies under data/backups are not live databases.
        if excluded in real.parents or (data_dir / "backups").resolve() in real.parents:
            continue
        with open(path, "rb") as fh:
            if fh.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
                continue
        found[real] = path
    return sorted(found.values())


def _backup_name(path: Path) -> str:
    """The path of a database inside a backup: relative, never escaping the backup directory."""
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        return os.path.join("external", *path.resolve().parts[1:])


def _copy_database(source: Path, destination: Path) -> None:
    """Takes a consistent copy of a database that may be in use and checks that it is readable.

    Raises:
        sqlite3.Error: The copy failed, or the database is damaged.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"{source.resolve().as_uri()}?mode=rw", uri=True, timeout=30.0)
    try:
        dst = sqlite3.connect(str(destination))
        try:
            src.backup(dst)
            # Damaged pages are copied without an error.
            problem = dst.execute("PRAGMA quick_check(1)").fetchone()[0]
            if problem != "ok":
                raise sqlite3.DatabaseError(f"the database is damaged: {problem}")
        finally:
            dst.close()
    finally:
        src.close()


def _snapshot_qdrant(target: QdrantTarget, directory: Path, client: Optional[httpx.Client] = None) -> str:
    """Creates a collection snapshot, downloads it and removes the server's copy.

    Returns:
        The snapshot file name inside ``directory``.
    """
    own = client is None
    headers = {"api-key": target.api_key} if target.api_key else {}
    client = client or httpx.Client(timeout=httpx.Timeout(1800.0, connect=10.0))
    base = f"{target.url.rstrip('/')}/collections/{target.collection}/snapshots"
    try:
        response = client.post(base, params={"wait": "true"}, headers=headers)
        response.raise_for_status()
        name = os.path.basename(response.json()["result"]["name"])
        try:
            with client.stream("GET", f"{base}/{name}", headers=headers) as download:
                download.raise_for_status()
                with open(directory / name, "wb") as fh:
                    for chunk in download.iter_bytes(1024 * 1024):
                        fh.write(chunk)
        finally:
            # Left on the server, every night's snapshot would pile up there.
            try:
                client.delete(f"{base}/{name}", params={"wait": "true"}, headers=headers).raise_for_status()
            except httpx.HTTPError as e:
                log.warning(f"Could not delete Qdrant snapshot {name} on the server: {e}")
        return name
    finally:
        if own:
            client.close()


def _finished_backups(root: Path) -> List[Path]:
    """Finished backups, oldest first."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and _STAMP.match(p.name) and (p / _MANIFEST).is_file())


def _contents(backup: Path) -> Set[str]:
    """Read a backup's inventory, raising if it cannot be trusted."""
    manifest = json.loads((backup / _MANIFEST).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("databases"), list):
        raise ValueError(f"Invalid backup manifest: {backup}")
    databases = manifest["databases"]
    if any(not isinstance(database, str) for database in databases):
        raise ValueError(f"Invalid database inventory: {backup}")
    return set(databases) | ({"qdrant"} if manifest.get("qdrant") else set())


def rotate(root: Path, keep: int) -> List[str]:
    """Deletes backups beyond the newest ``keep``.

    The newest backup holding a given database or the Qdrant snapshot is kept even when older
    than that, so a database that stays damaged or missing, or a Qdrant that stays down,
    cannot rotate away the last good copy.

    Returns:
        The names of the deleted backups.
    """
    backups = _finished_backups(root)
    # Validate every inventory before deleting any backup.
    inventory = {backup: _contents(backup) for backup in backups}
    removed = []
    seen: Set[str] = set()
    for age, backup in enumerate(reversed(backups)):
        contents = inventory[backup]
        if age >= keep and contents <= seen:
            shutil.rmtree(backup)
            removed.append(backup.name)
        seen |= contents
    return removed


def backed_up_on(root: Path, day: datetime) -> bool:
    """Tells whether a finished backup was made on ``day``."""
    return any(b.name.startswith(day.strftime("%Y%m%d")) for b in _finished_backups(root))


def create_backup(
    config: BackupConfig,
    data_dir: str = "data",
    extra_databases: Sequence[str] = (),
    qdrant: Optional[QdrantTarget] = None,
    now: Optional[datetime] = None,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Backs up the databases and the collection, then rotates old backups. Blocking.

    Args:
        config: Where to write and how many to keep.
        data_dir: Where the databases live.
        extra_databases: Configured database paths that may be outside ``data_dir``.
        qdrant: The collection to snapshot, or None to skip it.
        now: Time to use for the backup name, in the owner time zone.
        client: HTTP client for Qdrant; only tests pass it.

    Returns:
        The manifest: ``name``, ``databases``, ``qdrant`` and ``errors``.

    Raises:
        OSError: There is not enough space, or nothing could be backed up.
    """
    root = Path(config.dir)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)  # copies of members' data
    for stale in root.iterdir():
        if stale.is_dir() and _PARTIAL.match(stale.name):
            shutil.rmtree(stale, ignore_errors=True)

    databases = find_databases(Path(data_dir), root, extra_databases)
    previous = _finished_backups(root)
    needed = sum(p.stat().st_size for p in databases)
    if previous and qdrant:
        needed += sum(p.stat().st_size for p in previous[-1].glob("*.snapshot"))
    free = shutil.disk_usage(root).free
    if free < needed * 1.1:
        raise OSError(f"Not enough space for a backup: {needed} bytes needed, {free} free")

    name = (now or datetime.now(configured_timezone())).strftime("%Y%m%d_%H%M%S")
    expected = {_backup_name(Path(path)) for path in extra_databases if path}
    inventory_errors = []
    for backup in previous:
        try:
            expected.update(_contents(backup) - {"qdrant"})
        except (OSError, ValueError) as error:
            # New copies can still be made, but rotation must wait until the inventory is repaired.
            inventory_errors.append(f"{backup.name}: could not read backup manifest: {error}")
    missing = expected - {_backup_name(database) for database in databases}
    work = root / f"{name}.partial"
    work.mkdir()
    manifest: Dict[str, Any] = {"name": name, "databases": [], "qdrant": None, "errors": list(inventory_errors)}
    manifest["errors"].extend(
        f"{database}: expected database is missing, empty or invalid" for database in sorted(missing)
    )
    try:
        for database in databases:
            inside = _backup_name(database)
            try:
                _copy_database(database, work / inside)
                manifest["databases"].append(inside)
            except (sqlite3.Error, OSError) as e:
                (work / inside).unlink(missing_ok=True)
                manifest["errors"].append(f"{database}: {e}")
        if qdrant:
            try:
                manifest["qdrant"] = _snapshot_qdrant(qdrant, work, client)
            except (httpx.HTTPError, OSError, KeyError, ValueError) as e:
                for partial in work.glob("*.snapshot"):
                    partial.unlink()
                manifest["errors"].append(f"qdrant: {e}")
        if not manifest["databases"] and not manifest["qdrant"]:
            raise OSError(f"Nothing could be backed up: {manifest['errors']}")
        (work / _MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        work.rename(root / name)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if not inventory_errors:
        rotate(root, config.keep)
    return manifest
