"""Knowledge merges, concurrent personal-memory writes and the storages behind them."""
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from starlette.requests import Request

from cogs.memory.db.connection import DatabaseConnection
from cogs.memory.db.knowledge_storage import KnowledgeStorage
from cogs.memory.db.procedural_storage import ProceduralStorage
from cogs.memory.users.manager import SQLiteUserManager
from cogs.userdata import UserDataCog, UserDataResponse
from dashboard.services.bot_caches import forget_member
from dashboard.routers import admin, user
from llm.memory.procedural import ProceduralMemoryProvider
from cogs.memory.users.models import UserInfo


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
    ([{"type": "reasoning", "text": "internal thought"}], "old"),
    ([{"type": "reasoning", "text": "private"}, {"type": "text", "text": "fact"}], "fact"),
])
async def test_only_real_text_replaces_the_knowledge(
    storage: ProceduralStorage, monkeypatch: pytest.MonkeyPatch,
    content: str | list[dict[str, str]], stored: str,
) -> None:
    """Only nonempty text blocks from the merge model may be persisted."""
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


@pytest.mark.asyncio
async def test_invalidation_during_a_read_cannot_repopulate_old_memory(
    storage: ProceduralStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dashboard edit must invalidate even a database read already in flight."""
    await storage.update_user_data("1", "n", procedural_memory="old")
    manager = SQLiteUserManager(storage)
    provider = ProceduralMemoryProvider(manager)
    original = manager.get_multiple_users
    read, release = asyncio.Event(), asyncio.Event()

    async def delayed_read(user_ids: list[str]) -> dict[str, UserInfo]:
        snapshot = await original(user_ids)
        read.set()
        await asyncio.wait_for(release.wait(), 2)
        return snapshot

    monkeypatch.setattr(manager, "get_multiple_users", delayed_read)
    pending = asyncio.create_task(provider.get(["1"]))
    await asyncio.wait_for(read.wait(), 2)
    await storage.update_user_data("1", "n", procedural_memory="edited")
    bot = SimpleNamespace(orchestrator=SimpleNamespace(
        context_manager=SimpleNamespace(procedural_provider=provider)
    ))
    await forget_member(bot, "1", erased=False)
    release.set()

    result = await asyncio.wait_for(pending, 2)
    assert result.user_info["1"].procedural_memory == "edited"
    assert (await provider.get(["1"])).user_info["1"].procedural_memory == "edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["edit", "clear", "admin_clear"])
async def test_dashboard_memory_write_waits_for_a_bot_merge(
    storage: ProceduralStorage, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, operation: str,
) -> None:
    """A dashboard write requested during a merge must apply after that merge."""
    cog = _cog(storage)
    await storage.update_user_data("1", "n", procedural_memory="original")
    started, release = asyncio.Event(), asyncio.Event()

    async def merge(*args: Any, **kwargs: Any) -> UserDataResponse:
        started.set()
        await asyncio.wait_for(release.wait(), 2)
        return UserDataResponse(procedural_memory="merged", user_background="", display_names=[])

    monkeypatch.setattr(cog, "_invoke_ai_merge_agent", merge)
    for module in (user, admin):
        monkeypatch.setattr(module, "_PROCEDURAL_DB", storage.db.db_path)
        monkeypatch.setattr(module, "ROOT_DIR", str(tmp_path))

    save = asyncio.create_task(cog._save_user_data("1", "n", "new", None))
    await asyncio.wait_for(started.wait(), 2)
    body = {"procedural_memory": "edited"} if operation == "edit" else {"confirm": True}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    request = Request({"type": "http", "app": SimpleNamespace(
        state=SimpleNamespace(bot=cog.bot)
    )}, receive)
    if operation == "edit":
        dashboard_write = user.update_procedural_memory(request, {"sub": "1"})
    elif operation == "clear":
        dashboard_write = user.delete_user_memory(request, {"sub": "1"})
    else:
        dashboard_write = admin.admin_delete_user_memory("1", request, {"sub": "1"})
    pending = asyncio.create_task(dashboard_write)
    # Allow the dashboard coroutine to reach its lock or complete its database write.
    done, _ = await asyncio.wait({pending}, timeout=0.1)
    release.set()
    await asyncio.wait_for(asyncio.gather(save, pending), 2)
    assert not done
    info = await storage.get_user_info("1")
    if operation == "edit":
        assert info.procedural_memory == "edited"
    else:
        assert info is None


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", " \n", [{"type": "text", "text": "fact"}]])
async def test_storage_rejects_nontext_or_empty_knowledge(
    storage: ProceduralStorage, content: str | list[dict[str, str]]
) -> None:
    """Even a direct storage caller cannot replace knowledge with invalid text."""
    knowledge = KnowledgeStorage(storage.db)
    await knowledge.update_knowledge("guild", "1", "old")
    with pytest.raises(ValueError):
        await knowledge.update_knowledge("guild", "1", content)
    assert await knowledge.get_knowledge("guild", "1") == "old"


@pytest.mark.asyncio
async def test_failed_knowledge_read_does_not_trigger_a_merge(
    storage: ProceduralStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read must be distinguished from knowledge that has never been saved."""
    cog = _cog(storage)
    knowledge = cog.knowledge_storage
    await knowledge.update_knowledge("guild", "1", "old")
    original_read = knowledge._get_knowledge_sync

    def fail_read(target_type: str, target_id: str) -> str:
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(knowledge, "_get_knowledge_sync", fail_read)
    merge = AsyncMock(return_value="new")
    monkeypatch.setattr(cog, "_invoke_knowledge_merge_agent", merge)
    result = await cog._save_knowledge_data("guild", "1", "new", "general", None)
    monkeypatch.setattr(knowledge, "_get_knowledge_sync", original_read)

    assert not result.startswith("Successfully")
    merge.assert_not_awaited()
    assert await knowledge.get_knowledge("guild", "1") == "old"
