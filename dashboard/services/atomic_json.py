"""Writing a JSON file so that a crash never leaves a half-written one behind."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def write_json_atomic(path: str | os.PathLike[str], data: Any, indent: int = 2) -> None:
    """Writes ``data`` next to ``path`` and then swaps it in, so readers see the old or the new file.

    Args:
        path: The file to replace.
        data: JSON-serializable content.
        indent: Indentation of the written file.
    """
    destination = Path(path)
    fd, temp_path = tempfile.mkstemp(dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, destination)
    finally:
        Path(temp_path).unlink(missing_ok=True)
