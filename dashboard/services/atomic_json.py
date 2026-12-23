"""Writing a JSON file so that a crash never leaves a half-written one behind."""

from __future__ import annotations

import json
import os
from typing import Any


def write_json_atomic(path: str | os.PathLike[str], data: Any, indent: int = 2) -> None:
    """Writes ``data`` next to ``path`` and then swaps it in, so readers see the old or the new file.

    Args:
        path: The file to replace.
        data: JSON-serializable content.
        indent: Indentation of the written file.
    """
    temp_path = f"{os.fspath(path)}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise
