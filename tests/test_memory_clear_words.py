"""/memory clear forgets what the member said: the words and emojis counted from their messages."""

from __future__ import annotations

from pathlib import Path
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from cogs.memory.db.connection import DatabaseConnection
from cogs.memory.db.procedural_storage import ProceduralStorage
from cogs.memory.db.stats_storage import StatsStorage
from cogs.memory.users.manager import SQLiteUserManager
from cogs.userdata import ClearMemoryConfirmView, UserDataCog

USER = 608669094580977665
GUILD = "903273027993743381"


class _Response:
    async def edit_message(self, **kwargs: Any) -> None:
        pass


class _Interaction:
    def __init__(self) -> None:
        self.user = SimpleNamespace(id=USER, display_name="pig", name="pig")
        self.guild_id = int(GUILD)
        self.guild = SimpleNamespace(id=int(GUILD))
        self.response = _Response()
        self.edits: List[Dict[str, Any]] = []

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


@pytest.mark.asyncio
async def test_erasing_from_the_button_forgets_the_words_but_keeps_the_counts(tmp_path: Path) -> None:
    db = DatabaseConnection(tmp_path / "procedural.db")
    stats = StatsStorage(db)
    procedural = ProceduralStorage(db)
    await procedural.update_user_data(discord_id=str(USER), discord_name="pig", procedural_memory="likes pizza")
    await stats.upsert_user_stats(str(USER), GUILD, "publicword 😀", "1", "2026-10-20T04:00:00Z", public=True)
    bot = SimpleNamespace(get_cog=lambda name: None, orchestrator=None)
    cog = UserDataCog(bot, SQLiteUserManager(procedural))
    cog._translate = lambda guild_id, *path, fallback_key=None, **kwargs: fallback_key
    interaction = _Interaction()

    await ClearMemoryConfirmView(cog, user_id=USER, guild_id=GUILD).confirm.callback(interaction)

    assert interaction.edits[-1]["content"] == "clear_success"
    assert await stats.get_user_public_terms(str(USER), GUILD, "word", ["1"]) == []
    kept = await stats.get_user_stats(str(USER), GUILD)
    assert kept["top_words"] == {} and kept["top_emojis"] == {} and kept["total_messages"] == 1
    # A new message starts the words over: the forgotten ones do not come back.
    await stats.upsert_user_stats(str(USER), GUILD, "freshword", "1", "2026-10-21T04:00:00Z", public=True)
    assert await stats.get_user_public_terms(str(USER), GUILD, "word", ["1"]) == [("freshword", 1)]
    assert (await stats.get_user_stats(str(USER), GUILD))["top_words"] == {"freshword": 1}


@pytest.mark.asyncio
async def test_a_member_with_only_counted_words_can_still_erase_them(tmp_path: Path) -> None:
    db = DatabaseConnection(tmp_path / "procedural.db")
    stats = StatsStorage(db)
    await stats.upsert_user_stats(str(USER), GUILD, "publicword", "1", "2026-10-20T04:00:00Z", public=True)

    assert await ProceduralStorage(db).delete_user_data(str(USER)) is True
    assert await stats.get_user_public_terms(str(USER), GUILD, "word", ["1"]) == []


@pytest.mark.asyncio
async def test_dashboard_clear_keeps_community_activity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Self-service erases personal memory while retaining community statistics."""
    from cogs.community_lib.store import CommunityStore
    from dashboard.routers import user
    from dashboard.services.stats_collector import StatsCollector
    from starlette.requests import Request

    db = DatabaseConnection(tmp_path / "procedural.db")
    procedural = ProceduralStorage(db)
    stats = StatsStorage(db)
    await procedural.update_user_data(str(USER), "pig", procedural_memory="likes pizza")
    await stats.upsert_user_stats(str(USER), GUILD, "pizza", "1", "2026-10-20T04:00:00Z", public=True)
    stats_path = tmp_path / "data" / "stats" / "stats.db"
    stats_path.parent.mkdir(parents=True)
    collector = StatsCollector(str(stats_path))
    await collector.initialize()
    await collector.record_message(GUILD, str(USER), "1", 100.0)
    community = CommunityStore(tmp_path / "data" / "community.db")
    community.set_birthday(int(GUILD), USER, 12, 24)
    community.unlock(int(GUILD), USER, ["test_achievement"], 100.0)
    community.add_quote(int(GUILD), 10, 1, USER, 100.0)
    monkeypatch.setattr(user, "_PROCEDURAL_DB", db.db_path)
    monkeypatch.setattr(user, "ROOT_DIR", str(tmp_path))

    async def receive() -> dict[str, Any]:
        """Provide the confirmed request body."""
        return {"type": "http.request", "body": b'{"confirm": true}', "more_body": False}

    bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(store=community) if name == "CommunityCog" else None)
    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(bot=bot))}, receive)
    response = await user.delete_user_memory(request, {"sub": str(USER)})

    assert await procedural.get_user_info(str(USER)) is None
    kept = await stats.get_user_stats(str(USER), GUILD)
    assert kept["total_messages"] == 1 and kept["top_words"] == {}
    assert await stats.get_user_public_terms(str(USER), GUILD, "word", ["1"]) == []
    assert await collector.message_counts_by_user(GUILD, 0, 200) == [(str(USER), 1)]
    assert community.get_birthday(int(GUILD), USER) == (12, 24)
    assert community.achievements(int(GUILD), USER) == [("test_achievement", 100.0)]
    assert community.read_quote(10).author_id == USER
    assert "personal memory" in json.loads(response.body)["detail"].lower()


@pytest.mark.parametrize("language,phrase", [("en_US", "personal memory"), ("zh_TW", "個人記憶"),
                                            ("zh_CN", "个人记忆"), ("ja_JP", "個人の記憶")])
def test_clear_confirmations_describe_personal_memory(language: str, phrase: str) -> None:
    """Both confirmation paths describe the narrow deletion scope in each language."""
    path = Path(__file__).resolve().parents[1] / "translations" / language / "commands" / "userdata.json"
    strings = json.loads(path.read_text(encoding="utf-8"))["userdata"]
    assert phrase in strings["responses"]["clear_confirm"]
    assert phrase in strings["ai_confirm"]["clear_memory"]


def test_clear_fallback_and_dashboard_describe_personal_memory() -> None:
    """Fallback and dashboard strings accurately describe self-service clearing."""
    from addons import confirm
    from cogs.userdata import FALLBACK_TRANSLATIONS

    assert "personal memory" in FALLBACK_TRANSLATIONS["clear_confirm"]
    assert "personal memory" in confirm._MEMBER_FALLBACK["clear_memory"]
    root = Path(__file__).resolve().parents[1] / "dashboard-frontend" / "src" / "i18n" / "locales"
    for locale, phrase in (("en.json", "personal memory"), ("zh-TW.json", "個人記憶")):
        strings = json.loads((root / locale).read_text(encoding="utf-8"))["user"]
        assert phrase in strings["deleteDescription"]
        assert phrase in strings["deleteConfirmCheck"]
