"""List stored system prompt lengths without exposing prompt content.

Run with a channel configuration directory, for example:
    python scripts/list_custom_prompts.py data/channel_configs
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence


def _mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Invalid prompt configuration structure")
    return value


def _length(value: Any) -> int:
    if not isinstance(value, str):
        raise ValueError("Invalid stored prompt content")
    return len(value)


def _row(
    guild_id: str, channel_id: str | None, level: dict[str, Any], legacy_modules: dict[str, Any]
) -> dict[str, str | int | None]:
    prompt_length = _length(level.get("prompt", level.get("content", "")))
    module_lengths = sum(
        _length(content)
        for modules in (legacy_modules, _mapping(level.get("modules", {})), _mapping(level.get("custom_modules", {})))
        for content in modules.values()
    )
    return {
        "guild_id": guild_id,
        "channel_id": channel_id,
        "level": "server" if channel_id is None else "channel",
        "prompt_length": prompt_length,
        "modules_length": module_lengths,
        "append_length": _length(level.get("append_content", "")),
    }


def inventory(config_dir: Path) -> list[dict[str, str | int | None]]:
    """Read guild JSON files and return lengths at every configured scope.

    Disabled settings and legacy stored modules are included. Lengths count
    Unicode characters in the stored strings, summed across stored modules.

    Args:
        config_dir: Directory containing guild channel configuration JSON files.

    Returns:
        Rows of IDs, scope and character counts, sorted by guild and channel.

    Raises:
        ValueError: A stored configuration is invalid.
        OSError: A configuration file or directory cannot be read.
    """
    rows = []
    for path in sorted(config_dir.iterdir()):
        if path.suffix != ".json" or not path.stem.isascii() or not path.stem.isdigit():
            continue
        guild_id = path.stem
        try:
            config = _mapping(json.loads(path.read_text(encoding="utf-8")))
            settings = _mapping(config.get("system_prompts", {}))
            server = _row(guild_id, None, _mapping(settings.get("server_level", {})), _mapping(settings.get("modules", {})))
            candidates = [server]
            for channel_id, level in sorted(_mapping(settings.get("channels", {})).items()):
                if not channel_id.isascii() or not channel_id.isdigit():
                    raise ValueError("Invalid channel ID")
                candidates.append(_row(guild_id, channel_id, _mapping(level), {}))
        except (OSError, ValueError) as error:
            # JSON errors may contain stored text; only identify the file by guild ID.
            raise ValueError(f"Unable to inventory guild {guild_id}") from error
        rows.extend(row for row in candidates if any(row[key] for key in ("prompt_length", "modules_length", "append_length")))
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    """Print a JSON inventory or a content-free error message."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config_dir", type=Path, help="Directory containing guild configuration JSON files")
    args = parser.parse_args(argv)
    try:
        rows = inventory(args.config_dir)
    except ValueError as error:
        parser.error(str(error))
    except OSError:
        parser.error("Unable to read the configuration directory")
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
