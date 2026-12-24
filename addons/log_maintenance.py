"""Compression and retention of the NDJSON logs under ``logs/{server}/{YYYYMMDD}/``."""

import gzip
import os
import re
import shutil
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from addons.logging import get_logger

log = get_logger(server_id="Bot", source=__name__)

# Only files the log writer itself creates are ever compressed or deleted.
_LOG_NAME = re.compile(r"^(debug|info|warning|error|critical)\.jsonl(\.gz)?$")
_DATE_NAME = re.compile(r"^\d{8}$")
# The writer files a record under its own UTC date, so yesterday can still get late records.
COMPRESS_AFTER_DAYS = 2


def _gz_path(path: Path) -> Path:
    return path.with_name(path.name + ".gz")


def has_log(path: Path) -> bool:
    """Tells whether a log file exists, plain or compressed.

    Args:
        path: The plain ``*.jsonl`` path.
    """
    return path.is_file() or _gz_path(path).is_file()


def iter_log_lines(path: Path) -> Iterator[str]:
    """Yields the lines of a log file, compressed part first.

    Args:
        path: The plain ``*.jsonl`` path; records written after compression live there.
    """
    # Opened before the archive is read, so compressing in the meantime cannot lose lines.
    try:
        plain = open(path, "r", encoding="utf-8")
    except FileNotFoundError:
        plain = None
    try:
        try:
            with gzip.open(_gz_path(path), "rt", encoding="utf-8") as archive:
                yield from archive
        except FileNotFoundError:
            pass
        if plain is not None:
            yield from plain
    finally:
        if plain is not None:
            plain.close()


def _compress(path: Path) -> None:
    """Moves ``path`` into ``path.gz``, appending if the archive exists; the original stays on failure."""
    target = _gz_path(path)
    temp = target.with_name(target.name + ".tmp")
    try:
        if target.exists():
            shutil.copyfile(target, temp)
        else:
            temp.unlink(missing_ok=True)
        with open(path, "rb") as source, gzip.open(temp, "ab", compresslevel=6) as archive:
            shutil.copyfileobj(source, archive)
        os.replace(temp, target)
        path.unlink()
    finally:
        temp.unlink(missing_ok=True)


def run_log_maintenance(config: Dict[str, Any], today: Optional[date] = None) -> Dict[str, int]:
    """Compresses old log files and, when enabled, deletes the expired ones.

    Args:
        config: The ``logging`` section of the base config.
        today: The current UTC date; only tests pass it.

    Returns:
        How many files were ``compressed``, ``deleted`` and ``failed``.
    """
    counts = {"compressed": 0, "deleted": 0, "failed": 0}
    rotation = config.get("rotation") or {}
    per_level = {str(k).upper(): v for k, v in (config.get("per_level_retention") or {}).items()}
    compress = bool(rotation.get("compress", True))
    delete = rotation.get("delete_expired") is True
    today = today or datetime.now(timezone.utc).date()
    base = Path(config.get("log_base_path", "logs"))
    if not base.is_dir():
        return counts

    for date_dir in base.glob("*/*"):
        if not _DATE_NAME.match(date_dir.name) or not date_dir.is_dir():
            continue
        try:
            age = (today - datetime.strptime(date_dir.name, "%Y%m%d").date()).days
        except ValueError:
            continue
        for path in list(date_dir.iterdir()):
            match = _LOG_NAME.match(path.name)
            if not match or not path.is_file():
                continue
            try:
                retention = int(per_level.get(match.group(1).upper(), rotation.get("retention_days", 300)))
                if delete and retention > 0 and age > retention:
                    path.unlink()
                    counts["deleted"] += 1
                elif compress and match.group(2) is None and age >= COMPRESS_AFTER_DAYS:
                    _compress(path)
                    counts["compressed"] += 1
            except (OSError, ValueError) as e:
                counts["failed"] += 1
                log.warning(f"Log maintenance failed for {path}: {e}")
        if delete:
            try:
                date_dir.rmdir()  # only succeeds when empty
            except OSError:
                pass
    return counts
