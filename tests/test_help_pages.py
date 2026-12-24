"""/help shows one category at a time and stays within Discord's message limits."""

import importlib
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Iterator, List

import pytest
from discord import app_commands
from discord.ext import commands

from cogs import help as help_module

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = ("zh_TW", "zh_CN", "en_US", "ja_JP")
_PROJECT_PACKAGES = ("addons", "cogs", "llm")


def _all_cogs() -> Dict[str, commands.Cog]:
    """Every cog of the bot, without running ``__init__`` (app commands exist without it)."""
    cogs: Dict[str, commands.Cog] = {}
    for path in sorted((ROOT / "cogs").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "commands.Cog" not in source and "commands.GroupCog" not in source:
            continue
        module = importlib.import_module(".".join(path.relative_to(ROOT).with_suffix("").parts))
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, commands.Cog) and cls.__module__ == module.__name__:
                cog = cls.__new__(cls)
                cogs[cog.qualified_name] = cog
    return cogs


@pytest.fixture(autouse=True)
def _keep_cog_imports_local() -> Iterator[None]:
    """Forgets the modules these tests import, so importing every cog cannot change later tests."""
    before = dict(sys.modules)
    attributes = {name: dict(vars(module)) for name, module in before.items() if name == "cogs" or name.startswith("cogs.")}
    yield
    for name in [name for name in sys.modules if name not in before and name.split(".")[0] in _PROJECT_PACKAGES]:
        del sys.modules[name]
    # Importing a submodule also binds it on its parent package; put the parents back as well.
    for name, saved in attributes.items():
        namespace = vars(before[name])
        for added in set(namespace) - set(saved):
            del namespace[added]
        namespace.update(saved)


def _typed_commands(cog: commands.Cog) -> List[str]:
    group = getattr(cog, "app_command", None)
    names: List[str] = []
    for root in [group] if group is not None else cog.get_app_commands():
        names.append(root.qualified_name)
        if isinstance(root, app_commands.Group):
            names.extend(sub.qualified_name for sub in root.walk_commands())
    return names


def _help_cog(language: str, cogs: Dict[str, commands.Cog]) -> help_module.HelpCog:
    cog = help_module.HelpCog(SimpleNamespace(cogs=cogs))
    cog.lang_manager = SimpleNamespace(
        get_server_lang=lambda guild_id: language,
        translate=lambda guild_id, *keys, **kwargs: f"[Translation not found: {'.'.join(keys)}]",
    )
    return cog


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_command_is_on_a_page_within_the_limits(language: str) -> None:
    cogs = _all_cogs()
    pages = _help_cog(language, cogs)._build_help_pages("1", "Help", "All commands")

    assert len(pages) <= 25
    for label, embed in pages:
        assert len(label) <= 100
        assert len(embed) <= 6000
        assert len(embed.fields) <= 25
        assert all(len(field.value) <= 1024 for field in embed.fields)

    text = "\n".join(field.value for _, embed in pages for field in embed.fields)
    expected = [name for cog in cogs.values() for name in _typed_commands(cog)]
    assert any(name.startswith("music ") for name in expected)
    assert [name for name in expected if f"`/{name}`" not in text] == []


def test_every_cog_has_a_category() -> None:
    listed = {name for names in help_module.CATEGORY_COGS.values() for name in names}

    unlisted = [name for name, cog in _all_cogs().items() if _typed_commands(cog) and name not in listed]

    assert unlisted == []


@pytest.mark.asyncio
async def test_choosing_a_category_swaps_the_page() -> None:
    pages = _help_cog("en_US", _all_cogs())._build_help_pages("1", "Help", "All commands")
    view = help_module.HelpView(pages, "Pick one")
    view.select._values = ["1"]
    shown = []

    async def edit_message(**kwargs: object) -> None:
        shown.append(kwargs["embed"])

    await view._show_page(SimpleNamespace(response=SimpleNamespace(edit_message=edit_message)))

    assert shown == [pages[1][1]]
    assert [option.default for option in view.select.options][:2] == [False, True]
