"""Knowledge merges, concurrent personal-memory writes and the storages behind them."""
import asyncio
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from cogs.memory.db.connection import DatabaseConnection
from cogs.memory.db.knowledge_storage import KnowledgeStorage
from cogs.memory.db.procedural_storage import ProceduralStorage
from cogs.memory.users.manager import SQLiteUserManager
from cogs.userdata import UserDataCog, UserDataResponse


@pytest.fixture
def storage(tmp_path):
    db = DatabaseConnection(tmp_path / "p.db")
    yield ProceduralStorage(db)
    db.close_connections()


def _cog(storage) -> UserDataCog:
    return UserDataCog(SimpleNamespace(orchestrator=None), user_manager=SQLiteUserManager(storage))


@pytest.mark.asyncio
@pytest.mark.parametrize("content, stored", [
    ([{"type": "text", "text": "# KB\nfact"}], "# KB\nfact"), ("", "old"), ([], "old"), ("  \n", "old"),
])
async def test_only_real_text_replaces_the_knowledge(storage, monkeypatch, content, stored):
    cog = _cog(storage)
    await cog.knowledge_storage.update_knowledge("guild", "1", "old")
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content=content)))
    module = UserDataCog._invoke_knowledge_merge_agent.__globals__
    monkeypatch.setitem(module, "ModelManager", lambda: SimpleNamespace(get_model=lambda *a, **k: ("m", None)))
    monkeypatch.setitem(module, "create_model_instance", lambda *a, **k: model)

    result = await cog._save_knowledge_data("guild", "1", "new", "general", None)

    assert await cog.knowledge_storage.get_knowledge("guild", "1") == stored
    assert result.startswith("Successfully") == (stored != "old")


def _slow_merge(cog) -> None:
    async def merge(existing, new_data, user_id, *, guild_id="0"):
        old = existing.procedural_memory if existing else None
        await asyncio.sleep(0.05)
        return UserDataResponse(procedural_memory=f"{old or ''}|{new_data}", user_background="", display_names=[])

    cog._invoke_ai_merge_agent = merge


@pytest.mark.asyncio
async def test_concurrent_saves_keep_both_facts(storage):
    cog = _cog(storage)
    _slow_merge(cog)
    await asyncio.gather(
        cog._save_user_data("1", "n", "FACT_A", None), cog._save_user_data("1", "n", "FACT_B", None)
    )
    memory = (await storage.get_user_info("1")).procedural_memory
    assert "FACT_A" in memory and "FACT_B" in memory


@pytest.mark.asyncio
async def test_clear_during_a_save_is_not_undone(storage):
    cog = _cog(storage)
    _slow_merge(cog)
    save = asyncio.create_task(cog._save_user_data("1", "n", "SECRET", None))
    await asyncio.sleep(0.02)
    await cog._clear_user_data("1", None)
    await save
    assert await storage.get_user_info("1") is None


@pytest.mark.asyncio
async def test_an_erase_by_another_connection_is_seen(storage):
    await storage.update_user_data("1", "n", procedural_memory="SECRET")
    assert (await storage.get_user_info("1")).procedural_memory == "SECRET"
    other = sqlite3.connect(storage.db.db_path)
    other.execute("UPDATE users SET procedural_memory = NULL WHERE discord_id = '1'")
    other.commit()
    other.close()
    assert (await storage.get_user_info("1")).procedural_memory is None
    assert (await storage.get_users_info(["1"]))["1"].procedural_memory is None


@pytest.mark.asyncio
async def test_a_locked_database_does_not_freeze_the_event_loop(storage):
    knowledge = KnowledgeStorage(storage.db)
    await knowledge.update_knowledge("guild", "1", "old")
    other = sqlite3.connect(storage.db.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    save = asyncio.create_task(knowledge.update_knowledge("guild", "1", "new"))
    longest, previous = 0.0, time.monotonic()
    for _ in range(20):
        await asyncio.sleep(0.02)
        longest, previous = max(longest, time.monotonic() - previous), time.monotonic()
    other.execute("COMMIT")
    other.close()
    assert await save
    assert longest < 0.3
