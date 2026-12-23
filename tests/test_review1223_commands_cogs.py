"""Regression tests for /system_prompt, /search, GIFs, summaries and the message menus."""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
import requests

from addons.rate_limiter import LimitRule, RateLimiter
from cogs import gif_tools, internet_search, message_menus, summarizer
from cogs.system_prompt import commands as sp_commands
from cogs.system_prompt import views as sp_views
from cogs.system_prompt.exceptions import SystemPromptError
from cogs.system_prompt.manager import SystemPromptManager
from cogs.system_prompt_manager import SystemPromptManagerCog
from tests.test_message_understanding import _Interaction, _bot, _cog, _model, _msg
from tests.test_message_understanding import _Channel as _History

pytestmark = pytest.mark.asyncio
ERRORS = json.loads(Path("translations/en_US/commands/system_prompt.json").read_text(encoding="utf-8"))["errors"]


class _Lang:
    def translate(self, guild_id, *keys, **kwargs):
        text = ERRORS.get(keys[-1], keys[-1])
        return text.format(**kwargs) if kwargs else text


def _click(lang=None):
    sent = []

    async def send(content=None, **kwargs):
        sent.append(kwargs.get("embed") or content)

    done = SimpleNamespace(value=False)

    async def respond(content=None, **kwargs):
        done.value = True
        await send(content, **kwargs)

    guild = SimpleNamespace(id=1)
    return SimpleNamespace(
        sent=sent, guild=guild, guild_id=1, user=SimpleNamespace(id=2), channel=SimpleNamespace(id=10, name="c"),
        client=SimpleNamespace(get_cog=lambda name: lang),
        response=SimpleNamespace(send_message=respond, is_done=lambda: done.value),
        followup=SimpleNamespace(send=send),
    )


@pytest.fixture
def manager(tmp_path):
    made = SystemPromptManager.__new__(SystemPromptManager)
    made.bot = SimpleNamespace(get_cog=lambda name: None)
    made.logger = logging.getLogger("test")
    made.data_dir = tmp_path
    made.clear_cache = lambda *a, **k: None
    made._legacy_force_clear_all_caches = lambda *a, **k: None
    return made


def _store(manager, server=None, channels=None):
    config = manager._get_default_config()
    config["system_prompts"].update(server_level=server or {}, channels=channels or {})
    manager._save_guild_config("1", config)


def _confirm(monkeypatch):
    class _Yes:
        result = True

        def __init__(self, **kwargs):
            pass

        async def wait(self):
            return None

    monkeypatch.setattr(sp_views, "ConfirmationView", _Yes)


async def test_the_server_prompt_can_be_removed(manager, monkeypatch):
    _confirm(monkeypatch)
    _store(manager, server={"prompt": "x"})
    view = SimpleNamespace(manager=manager, permission_validator=SimpleNamespace(validate_permission_or_raise=lambda *a: None))
    button = sp_views.RemoveButton("Remove", "server")
    monkeypatch.setattr(type(button), "view", property(lambda self: view))
    monkeypatch.setattr(sp_views, "isinstance", lambda *a: True, raising=False)
    interaction = _click()
    await button.callback(interaction)
    assert not manager._load_guild_config("1")["system_prompts"]["server_level"], interaction.sent


async def test_reset_all_works_with_only_channel_prompts(manager, monkeypatch):
    _confirm(monkeypatch)
    _store(manager, channels={"10": {"prompt": "x"}, "11": {"prompt": "y"}})
    view = SimpleNamespace(manager=manager, permission_validator=SimpleNamespace(validate_permission_or_raise=lambda *a: None))
    button = sp_views.ResetButton("Reset", "all")
    monkeypatch.setattr(type(button), "view", property(lambda self: view))
    monkeypatch.setattr(sp_views, "isinstance", lambda *a: True, raising=False)
    await button.callback(_click())
    assert manager._load_guild_config("1")["system_prompts"]["channels"] == {}


async def test_the_copy_button_copies(manager, monkeypatch):
    _store(manager, channels={"10": {"prompt": "x"}})
    target = SimpleNamespace(name="target")
    view = SimpleNamespace(
        manager=manager, permission_validator=SimpleNamespace(validate_permission_or_raise=lambda *a: None),
        guild=SimpleNamespace(id=1, get_channel=lambda channel_id: target),
    )
    chosen = iter([SimpleNamespace(selected_channel_id="10"), SimpleNamespace(selected_channel_id="11")])
    monkeypatch.setattr(sp_views.discord.utils, "get", lambda *a, **k: next(chosen))
    view.children = []
    button = sp_views.CopyExecuteButton(label="Copy")
    monkeypatch.setattr(type(button), "view", property(lambda self: view))
    monkeypatch.setattr(sp_views, "isinstance", lambda *a: True, raising=False)
    interaction = _click()
    await button.callback(interaction)
    assert manager._load_guild_config("1")["system_prompts"]["channels"]["11"]["prompt"] == "x", interaction.sent


async def test_error_texts_have_their_placeholders_filled(monkeypatch):
    assert sp_views._failed(_click(_Lang()), "a {b}") == "Operation failed: a {b}"
    assert "{" not in sp_views._failed(_click(_Lang()))

    @sp_commands.handle_system_prompt_error
    async def command(self, interaction):
        raise SystemPromptError("boom")

    interaction = _click(_Lang())
    await command(None, interaction)
    assert interaction.sent == ["❌ Operation failed: boom"]


async def test_an_unexpected_command_error_is_reported(monkeypatch):
    reported = []

    async def report(error, *args):
        reported.append(error)

    monkeypatch.setattr(sp_commands.func, "report_error", report)

    @sp_commands.handle_system_prompt_error
    async def command(self, interaction):
        raise KeyError("x")

    interaction = _click(_Lang())
    await command(None, interaction)
    assert isinstance(reported[0], KeyError) and len(interaction.sent) == 1


async def test_rejoining_keeps_the_settings(manager):
    manager._save_guild_config("1", {"mode": "whitelist", "whitelist": ["5"]})
    cog = SimpleNamespace(manager=manager, logger=manager.logger)
    await SystemPromptManagerCog.on_guild_join(cog, SimpleNamespace(id=1, name="g"))
    assert manager._load_guild_config("1") == {"mode": "whitelist", "whitelist": ["5"]}
    await SystemPromptManagerCog.on_guild_join(cog, SimpleNamespace(id=2, name="new"))
    assert (manager.data_dir / "2.json").exists()


async def test_search_loads_without_chrome_and_food_search_reports_it(monkeypatch):
    def no_chrome():
        raise RuntimeError("no chrome")

    monkeypatch.setattr(internet_search, "get_restaurant_provider", no_chrome)
    monkeypatch.setattr(internet_search, "DB", lambda: None)
    monkeypatch.setattr(internet_search, "WeightedRecommender", lambda db: None)
    cog = internet_search.InternetSearchCog(None)
    with pytest.raises(RuntimeError):
        await cog.provider.async_search_list("ramen")
    await cog.cog_unload()


async def test_the_lazy_provider_works_with_a_search_only_provider(monkeypatch):
    class _Foursquare:
        async def search(self, keyword, lang="zh_TW"):
            return [keyword, lang]

    monkeypatch.setattr(internet_search, "get_restaurant_provider", _Foursquare)
    provider = internet_search.LazyRestaurantProvider()
    assert await provider.async_search_list("ramen", lang="ja_JP") == ["ramen", "ja_JP"]
    assert await provider.async_fetch_detail("url") == {}


@pytest.mark.parametrize("keyword", ["", "  ", "_"])
async def test_a_blank_food_search_picks_a_stored_keyword(keyword):
    stored, searched = [], []

    async def search(word, lang):
        searched.append(word)
        return []

    cog = internet_search.InternetSearchCog.__new__(internet_search.InternetSearchCog)
    cog.lang_manager = None
    cog.db = SimpleNamespace(getKeywords=lambda: [("",), ("ramen",)], checkKeyword=lambda keyword: False, storeKeyword=stored.append)
    cog.recommender = SimpleNamespace(suggest_keyword=lambda guild, words: words[0])
    cog.provider = SimpleNamespace(async_search_list=search)
    await cog.eat_search(SimpleNamespace(), keyword)
    assert searched == ["ramen"] and stored == []


async def test_search_counts_against_the_chat_limit():
    searches = []

    async def run(**kwargs):
        searches.append(kwargs)
        return "ok"

    cog = internet_search.InternetSearchCog.__new__(internet_search.InternetSearchCog)
    cog.bot = SimpleNamespace(rate_limiter=RateLimiter({"chat": LimitRule(1, 60)}))
    cog.lang_manager, cog.internet_search = None, run
    interaction = _Interaction(None)
    for _ in range(3):
        await internet_search.InternetSearchCog.search_command.callback(cog, interaction, None, "q")
    assert len(searches) == 1 and "Try again" in interaction.sent[-1]["content"]


async def test_the_tenor_key_is_not_reported(monkeypatch):
    seen = []

    def fail(url, params, timeout):
        raise requests.ConnectionError(f"{url}?key={params['key']}")

    async def report(error, context=""):
        import traceback
        seen.append("".join(traceback.format_exception(error)) + context)

    monkeypatch.setattr(gif_tools.requests, "get", fail)
    monkeypatch.setattr(gif_tools.func, "report_error", report)
    cog = gif_tools.GifTools.__new__(gif_tools.GifTools)
    cog.tenor_api_key, cog.lang_manager = "SECRETKEY", None
    note = lambda text, **kwargs: seen.append(str(text))  # noqa: E731
    cog.logger = SimpleNamespace(info=note, error=note, debug=note)
    assert await cog.search_gif("cat") == []
    assert "ConnectionError" in seen[-1] and "SECRETKEY" not in "".join(seen)


def _failing_model(monkeypatch, module):
    _model(monkeypatch, module)

    class _Agent:
        async def ainvoke(self, state):
            raise asyncio.TimeoutError

    monkeypatch.setattr(module, "create_agent", lambda **kwargs: _Agent())


async def test_a_summary_that_reached_the_model_is_charged(monkeypatch):
    _failing_model(monkeypatch, summarizer)
    bot = _bot()
    bot.rate_limiter = RateLimiter({"chat": LimitRule(1, 60)})
    await _cog(bot).summarize_from(_Interaction(_History([_msg(1, "hi", author=2)])), _msg(1))
    assert bot.rate_limiter.hit("chat", 42) > 0


async def test_an_explanation_that_reached_the_model_is_charged(monkeypatch):
    _failing_model(monkeypatch, message_menus)
    bot = _bot()
    bot.rate_limiter = RateLimiter({"chat": LimitRule(1, 60)})
    cog = message_menus.MessageMenus.__new__(message_menus.MessageMenus)
    cog.bot, cog.lang_manager = bot, None
    await cog.explain_menu(_Interaction(None), _msg(1, "hi", author=2))
    assert bot.rate_limiter.hit("chat", 42) > 0


def _room(blind: bool):
    permissions = lambda read: discord.Permissions(view_channel=True, read_message_history=read)  # noqa: E731
    members = [SimpleNamespace(bot=False, read=True), SimpleNamespace(bot=False, read=not blind)]
    guild = SimpleNamespace(members=members, default_role=None)
    return SimpleNamespace(guild=guild, permissions_for=lambda member: permissions(member.read))


async def test_a_summary_is_private_where_someone_cannot_read_the_history():
    assert summarizer._viewers_can_read_history(_room(blind=False))
    assert not summarizer._viewers_can_read_history(_room(blind=True))


async def test_a_failed_reminder_form_says_so(monkeypatch):
    async def report(*args):
        return None

    monkeypatch.setattr(message_menus.func, "report_error", report)
    edits = []

    async def edit(content):
        edits.append(content)

    modal = message_menus.RemindModal.__new__(message_menus.RemindModal)
    modal.cog, modal.guild_id = SimpleNamespace(lang_manager=None), "1"
    interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True), edit_original_response=edit)
    await modal.on_error(interaction, RuntimeError("x"))
    assert edits and "error" in edits[0]
