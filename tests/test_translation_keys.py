"""Every translation key written out in the code must exist in all four languages."""

import ast
import json
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = ("zh_TW", "zh_CN", "en_US", "ja_JP")
SECTIONS = ("commands", "system", "errors", "general", "story")
SOURCE_DIRS = ("addons", "cogs", "llm")


def _load(directory: Path) -> Dict[str, Any]:
    """Read a language folder the way LanguageManager does."""
    loaded: Dict[str, Any] = {}
    for path in directory.iterdir():
        if path.is_dir():
            loaded.setdefault(path.name, {}).update(_load(path))
        elif path.suffix == ".json":
            content = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(content, dict) and list(content) == [path.stem]:
                content = content[path.stem]
            loaded[path.stem] = content
    return loaded


def _literal_keys() -> Iterator[Tuple[str, Tuple[str, ...]]]:
    """``(where, key path)`` of every translate call whose path is made of string literals only."""
    for source_dir in SOURCE_DIRS:
        for path in (ROOT / source_dir).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if "translat" not in name.lower() and name not in ("_t", "t"):
                    continue
                keys = []
                for argument in node.args:
                    literal = isinstance(argument, ast.Constant) and isinstance(argument.value, str)
                    if not keys and not (literal and argument.value in SECTIONS):
                        continue
                    keys.append(argument.value if literal else None)
                if len(keys) > 1 and None not in keys:
                    yield f"{path.relative_to(ROOT)}:{node.lineno}", tuple(keys)


def test_every_literal_translation_key_exists_in_every_language() -> None:
    tables = {language: _load(ROOT / "translations" / language) for language in LANGUAGES}
    keys = list(_literal_keys())
    missing = []
    for where, key_path in keys:
        for language, table in tables.items():
            found: Any = table
            for key in key_path:
                found = found.get(key) if isinstance(found, dict) else None
            if not isinstance(found, str):
                missing.append(f"{where} {language} {'.'.join(key_path)}")

    assert len(keys) > 100, "the scan no longer finds the translate calls"
    assert not missing, "\n".join(missing)
