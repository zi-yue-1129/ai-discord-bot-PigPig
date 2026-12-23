"""Dashboard fixes from the 2026-12-23 review: access checks, limits, config safety, stale bot caches."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cogs.channel_manager import ChannelManager
from cogs.memory.db.connection import DatabaseConnection
from cogs.memory.db.procedural_storage import ProceduralStorage
from cogs.memory.users.manager import SQLiteUserManager
from dashboard.auth import discord_oauth
from dashboard.middleware import rate_limit
from dashboard.middleware.permission import get_current_user
from dashboard.routers import admin, guild, user
from dashboard.services.atomic_json import write_json_atomic
from dashboard.websocket import log_streamer as streamer_module
from llm.memory.procedural import ProceduralMemoryProvider

ROOT = Path(__file__).resolve().parents[1]
GUILD = "111"
MEMBER = "222"
OPEN, STAFF = "1001", "1002"
OWNER = {"sub": "1", "role": "owner", "guild_ids": []}
ADMIN = {"sub": MEMBER, "role": "admin", "guild_ids": [GUILD], "admin_guild_ids": [GUILD]}
PLAIN = {"sub": MEMBER, "role": "user", "guild_ids": [GUILD], "admin_guild_ids": []}


@pytest.fixture(autouse=True)
def _fresh_limits() -> Any:
    rate_limit.limiter.reset()
    yield
    rate_limit.limiter.reset()


class _Bot:
    """A bot in one guild with a channel everyone reads and one only staff reads."""

    def __init__(self, in_guild: bool = True, administrator: bool = False) -> None:
        self.member = SimpleNamespace(
            id=int(MEMBER), guild_permissions=SimpleNamespace(administrator=administrator)
        ) if in_guild else None
        self.guild = SimpleNamespace(id=int(GUILD), name="G", get_member=lambda uid: self.member)
        self.guild.text_channels = [self._channel(OPEN, "open", True), self._channel(STAFF, "staff-secret", administrator)]
        self.guild.channels = self.guild.text_channels
        self.guild.get_channel_or_thread = self.get_channel
        self.cogs: dict = {}
        self.get_cog = self.cogs.get
        self.vector_manager = None

    def _channel(self, channel_id: str, name: str, readable: bool) -> Any:
        permissions = SimpleNamespace(view_channel=readable, read_messages=readable, read_message_history=readable)
        return SimpleNamespace(
            id=int(channel_id), name=name, category=None, position=0, type=None, guild=self.guild,
            permissions_for=lambda member: permissions,
        )

    def get_guild(self, guild_id: int) -> Any:
        return self.guild if guild_id == int(GUILD) else None

    def get_channel(self, channel_id: int) -> Any:
        return next((c for c in self.guild.text_channels if c.id == channel_id), None)


def _client(bot: Any, payload: Optional[dict] = None) -> TestClient:
    app = FastAPI()
    app.state.bot = bot
    for router in (discord_oauth.router, admin.router, guild.router, user.router):
        app.include_router(router)
    if payload is not None:
        app.dependency_overrides[get_current_user] = lambda: payload
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def guild_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(guild, "_CHANNEL_CONFIG_DIR", tmp_path)
    prompt = tmp_path / "message_agent.yaml"
    prompt.write_text("identity:\n  content: base identity\n", encoding="utf-8")
    monkeypatch.setattr(guild, "_PROMPT_YAML", prompt)
    return tmp_path


def _saved(guild_dir: Path) -> dict:
    return json.loads((guild_dir / f"{GUILD}.json").read_text(encoding="utf-8"))


# ── Channel visibility and administrator rights ───────────────────────


def test_a_member_only_sees_channels_they_can_read(guild_dir: Path) -> None:
    url = f"/api/guild/{GUILD}/channels"
    assert [c["name"] for c in _client(_Bot(), PLAIN).get(url).json()["channels"]] == ["open"]
    assert _client(_Bot(in_guild=False), PLAIN).get(url).json()["channels"] == []
    assert len(_client(_Bot(), OWNER).get(url).json()["channels"]) == 2


@pytest.mark.parametrize("suffix", ["prompt", "prompt/modules"])
def test_a_member_cannot_read_a_private_channels_prompt(guild_dir: Path, suffix: str) -> None:
    client = _client(_Bot(), PLAIN)
    assert client.get(f"/api/guild/{GUILD}/channels/{STAFF}/{suffix}").status_code == 403
    assert client.get(f"/api/guild/{GUILD}/channels/{OPEN}/{suffix}").status_code == 200


@pytest.mark.parametrize("bot", [_Bot(in_guild=False), _Bot(administrator=False)])
def test_a_former_administrator_cannot_write_with_an_old_token(guild_dir: Path, bot: Any) -> None:
    response = _client(bot, ADMIN).put(f"/api/guild/{GUILD}/channels/{OPEN}/prompt", json={"prompt": "x"})
    assert response.status_code == 403
    assert not (guild_dir / f"{GUILD}.json").exists()


def test_a_current_administrator_can_write(guild_dir: Path) -> None:
    client = _client(_Bot(administrator=True), ADMIN)
    assert client.put(f"/api/guild/{GUILD}/channels/{OPEN}/prompt", json={"prompt": "x"}).status_code == 200


# ── Guild configuration ───────────────────────────────────────────────


def test_modes_are_checked_and_inherit_removes_the_override(guild_dir: Path) -> None:
    client = _client(_Bot(), OWNER)
    url = f"/api/guild/{GUILD}/channels/{OPEN}"
    assert client.put(url, json={"channel_mode": "bogus"}).status_code == 400
    assert client.put(url, json={"guild_mode": ["x"]}).status_code == 400
    assert client.put(url, json={"channel_mode": "disabled"}).status_code == 200
    assert _saved(guild_dir)["channel_modes"] == {OPEN: "disabled"}
    assert client.put(url, json={"channel_mode": "inherit"}).status_code == 200
    assert _saved(guild_dir)["channel_modes"] == {}
    # The page changes the server mode through this pseudo channel.
    assert client.put(f"/api/guild/{GUILD}/channels/__guild__", json={"guild_mode": "whitelist"}).status_code == 200


def test_a_damaged_guild_file_is_not_overwritten(guild_dir: Path) -> None:
    path = guild_dir / f"{GUILD}.json"
    path.write_text('{"mode": "whitelist", "whi', encoding="utf-8")
    client = _client(_Bot(), OWNER)
    assert client.put(f"/api/guild/{GUILD}/channels/{OPEN}", json={"auto_response": True}).status_code == 500
    assert path.read_text(encoding="utf-8") == '{"mode": "whitelist", "whi'


def test_server_modules_go_where_the_bot_reads_them_and_apply_at_once(guild_dir: Path) -> None:
    legacy = {"system_prompts": {"enabled": True, "modules": {"interaction": "old"}}}
    (guild_dir / f"{GUILD}.json").write_text(json.dumps(legacy), encoding="utf-8")
    (guild_dir / "message_agent.yaml").write_text(
        "identity:\n  content: a\ninteraction:\n  content: b\n", encoding="utf-8"
    )
    bot = _Bot()
    managers = {name: MagicMock() for name in ("SystemPromptManagerCog", "SystemPromptCommands")}
    bot.cogs.update({name: SimpleNamespace(manager=manager) for name, manager in managers.items()})
    client = _client(bot, OWNER)
    url = f"/api/guild/{GUILD}/prompt/modules"

    shown = {m["name"]: m["custom_content"] for m in client.get(url).json()["modules"]}
    assert shown == {"identity": None, "interaction": "old"}

    assert client.put(f"{url}/identity", json={"custom_content": "I am a cat"}).status_code == 200
    prompts = _saved(guild_dir)["system_prompts"]
    assert prompts["server_level"]["modules"] == {"interaction": "old", "identity": "I am a cat"}
    assert "modules" not in prompts
    for manager in managers.values():
        manager.clear_cache.assert_called_once_with(GUILD)

    client.put(f"{url}/interaction", json={"reset": True})
    assert _saved(guild_dir)["system_prompts"]["server_level"]["modules"] == {"identity": "I am a cat"}


def test_a_failed_write_keeps_the_old_file(tmp_path: Path) -> None:
    path = tmp_path / "g.json"
    write_json_atomic(path, {"a": 1})
    with pytest.raises(TypeError):
        write_json_atomic(path, {"a": object()})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["g.json"]


def _manager(tmp_path: Path) -> ChannelManager:
    manager = ChannelManager(SimpleNamespace())
    manager.data_dir = str(tmp_path)
    return manager


def test_a_damaged_file_does_not_open_a_whitelisted_server(tmp_path: Path) -> None:
    path = tmp_path / f"{GUILD}.json"
    channel = SimpleNamespace(id=int(OPEN))
    running = _manager(tmp_path)
    running.save_config(GUILD, {"mode": "whitelist", "whitelist": [OPEN], "blacklist": []})
    assert running.load_config(GUILD)["whitelist"] == [OPEN]
    path.write_text('{"mode"', encoding="utf-8")

    # A running bot keeps the last good settings, and saving them repairs the file.
    config = running.load_config(GUILD)
    assert config["mode"] == "whitelist" and config["whitelist"] == [OPEN]

    # A restarted one has none: it stays silent and refuses to replace the file.
    restarted = _manager(tmp_path)
    assert restarted.is_allowed_channel(channel, GUILD)[0] is False

    async def save() -> None:
        restarted.save_config(GUILD, restarted.load_config(GUILD))

    with pytest.raises(ValueError):
        asyncio.run(save())
    assert path.read_text(encoding="utf-8") == '{"mode"'

    running.save_config(GUILD, config)
    assert restarted.is_allowed_channel(channel, GUILD)[0] is True


@pytest.mark.parametrize(("mode", "allowed"), [("disabled", False), ("inherit", False), ("story", True)])
def test_channel_modes_with_an_empty_whitelist(tmp_path: Path, mode: str, allowed: bool) -> None:
    manager = _manager(tmp_path)
    manager.save_config(GUILD, {"mode": "whitelist", "whitelist": [], "blacklist": [], "channel_modes": {OPEN: mode}})
    assert manager.is_allowed_channel(SimpleNamespace(id=int(OPEN)), GUILD)[0] is allowed


# ── Bot configuration files ───────────────────────────────────────────


@pytest.fixture()
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("base", "llm", "memory", "music"):
        (tmp_path / f"{name}.yaml").write_bytes((ROOT / "base_configs" / f"{name}.yaml").read_bytes())
    monkeypatch.setattr(admin, "_config_path", lambda file: str(tmp_path / f"{file}.yaml"))
    return tmp_path


@pytest.mark.parametrize(
    ("file", "change"),
    [
        ("llm", {"llm_call_timeout": None}),
        ("llm", {"llm_call_timeout": ""}),
        ("memory", {"processing_delay": ""}),
        ("memory", {"procedural_cache_ttl": "abc"}),
        ("music", {"ai": {"typo": 1}}),
        ("base", {"logging": {"console": None}}),
        ("base", {"rate_limits": {"chat": {"max_requests": "many"}}}),
        ("base", {"dashboard": {"cors_origins": []}}),
        ("base", {"dashboard": {"cors_origins": ["example.com"]}}),
        ("base", {"dashboard": {"port": "abc"}}),
        ("base", {"dashboard": None}),
    ],
)
def test_a_config_the_bot_could_not_run_with_is_refused(config_dir: Path, file: str, change: dict) -> None:
    before = (config_dir / f"{file}.yaml").read_bytes()
    response = _client(_Bot(), OWNER).put(f"/api/admin/config/{file}", json={"config": change})
    assert response.status_code == 400, response.text
    assert (config_dir / f"{file}.yaml").read_bytes() == before
    assert not list(config_dir.glob("*.tmp"))


@pytest.mark.parametrize("file", ["base", "llm", "memory", "music"])
def test_saving_a_config_page_unchanged_changes_nothing(config_dir: Path, file: str) -> None:
    path = config_dir / f"{file}.yaml"
    stored = yaml.safe_load(path.read_text(encoding="utf-8"))
    if file == "memory":
        stored["qdrant_api_key"] = "abcd-REAL-SECRET-wxyz"
        stored["provider_options"] = {"api_key": "short", "tokens": ["first-long-token", "tiny"], "list": [{"password": "hunter22"}]}
        path.write_text(yaml.safe_dump(stored), encoding="utf-8")
    client = _client(_Bot(), OWNER)

    shown = client.get(f"/api/admin/config/{file}")
    if file == "memory":
        for secret in ("REAL-SECRET", "short", "first-long-token", "tiny", "hunter22"):
            assert secret not in shown.text
    response = client.put(f"/api/admin/config/{file}", json={"config": shown.json()["config"]})

    assert response.status_code == 200, response.text
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == stored


def test_masked_secrets_follow_their_entry_and_are_never_stored(config_dir: Path) -> None:
    client = _client(_Bot(), OWNER)

    def put(value: Any) -> Any:
        return client.put("/api/admin/config/memory", json={"config": {"provider_options": {"tokens": value}}})

    def stored() -> list:
        return yaml.safe_load((config_dir / "memory.yaml").read_text(encoding="utf-8"))["provider_options"]["tokens"]

    assert put(["aaaa-first-1111", "bbbb-second-2222"]).status_code == 200
    assert put(["bbbb****2222"]).status_code == 200
    assert stored() == ["bbbb-second-2222"]
    assert put(["bbbb****2222", "a new token"]).status_code == 200
    assert stored() == ["bbbb-second-2222", "a new token"]
    assert put(["zzzz****9999"]).status_code == 400


def test_the_update_button_points_to_the_command() -> None:
    response = _client(_Bot(), OWNER).post("/api/admin/update/execute", json={"confirm": True})
    assert response.status_code == 501
    assert "/update_now" in response.json()["detail"]


# ── Limits ────────────────────────────────────────────────────────────


def test_login_endpoints_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(_Bot())
    codes = [client.get("/auth/discord/authorize-url").status_code for _ in range(40)]
    assert codes == [200] * 30 + [429] * 10
    assert client.get("/auth/me").status_code == 401


def test_normal_use_stays_under_the_api_limit(guild_dir: Path) -> None:
    client = _client(_Bot(), OWNER)
    codes = [client.get(f"/api/guild/{GUILD}/channels").status_code for _ in range(301)]
    assert codes == [200] * 300 + [429]


def test_a_huge_login_body_is_refused_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    called = MagicMock(side_effect=AssertionError("Discord must not be called"))
    monkeypatch.setattr(discord_oauth.httpx, "AsyncClient", called)
    client = _client(_Bot())
    chunks = []

    def body() -> Any:
        for _ in range(100):
            chunks.append(1)
            yield b"x" * 10_000

    assert client.post("/auth/discord/exchange", content=body()).status_code == 413
    assert client.post("/auth/discord/exchange", content=b"not json").status_code == 400
    called.assert_not_called()


# ── Members' memory ───────────────────────────────────────────────────


class _Memory:
    """A real procedural database with one member, and the bot's caches on top of it."""

    def __init__(self, path: Path) -> None:
        connection = sqlite3.connect(path)
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (discord_id TEXT PRIMARY KEY, discord_name TEXT, display_names TEXT,
                procedural_memory TEXT, user_background TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS user_stats (user_id TEXT, guild_id TEXT, total_messages INT, active_hours TEXT,
                top_channels TEXT, streak_days INT, last_active_at TEXT, first_message_at TEXT);
            """
        )
        connection.execute(
            "INSERT INTO users VALUES (?, 'n', '[]', 'SECRET pref', 'old background', NULL)", (MEMBER,)
        )
        connection.execute(
            "INSERT INTO user_stats VALUES (?, ?, 5, '{}', ?, 1, NULL, NULL)",
            (MEMBER, GUILD, json.dumps({OPEN: 3, STAFF: 2, "9999": 1})),
        )
        connection.commit()
        connection.close()
        storage = ProceduralStorage(DatabaseConnection(str(path)))
        self.provider = ProceduralMemoryProvider(SQLiteUserManager(storage))
        self.episodic = MagicMock()

    def attach(self, bot: Any) -> None:
        bot.orchestrator = SimpleNamespace(
            context_manager=SimpleNamespace(procedural_provider=self.provider, episodic_provider=self.episodic)
        )

    def seen_by_bot(self) -> Any:
        """The memory the bot would put into the next prompt."""
        return asyncio.run(self.provider.get([MEMBER])).user_info.get(MEMBER)


@pytest.fixture()
def memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Memory:
    path = tmp_path / "procedural.db"
    result = _Memory(path)
    for module in (admin, user):
        monkeypatch.setattr(module, "_PROCEDURAL_DB", path)
        monkeypatch.setattr(module, "ROOT_DIR", str(tmp_path))
    return result


@pytest.mark.parametrize(
    ("url", "payload"), [("/api/user/memory", PLAIN), (f"/api/admin/users/{MEMBER}/memory", OWNER)]
)
def test_the_running_bot_forgets_an_erased_member(memory: _Memory, url: str, payload: dict) -> None:
    bot = _Bot()
    memory.attach(bot)
    assert memory.seen_by_bot().procedural_memory == "SECRET pref"

    assert _client(bot, payload).request("DELETE", url, json={"confirm": True}).status_code == 200

    assert memory.seen_by_bot() is None
    memory.episodic.forget_user.assert_called_once_with(int(MEMBER))


def test_the_running_bot_sees_an_edited_memory(memory: _Memory) -> None:
    bot = _Bot()
    memory.attach(bot)
    assert memory.seen_by_bot().procedural_memory == "SECRET pref"

    response = _client(bot, PLAIN).put("/api/user/memory/procedural", json={"procedural_memory": "likes tea"})

    assert response.status_code == 200, response.text
    assert memory.seen_by_bot().procedural_memory == "likes tea"


def test_a_memory_text_has_a_length_limit(memory: _Memory) -> None:
    bot = _Bot()
    memory.attach(bot)
    client = _client(bot, PLAIN)
    url = "/api/user/memory/procedural"
    assert client.put(url, json={"user_background": "字" * 4000}).status_code == 200
    assert client.put(url, json={"user_background": "字" * 4001}).status_code == 400
    assert client.put(url, json={"procedural_memory": "x" * 100_000}).status_code == 413


def test_an_admin_delete_reports_that_the_vectors_are_still_there(memory: _Memory) -> None:
    bot = _Bot()
    memory.attach(bot)
    store = SimpleNamespace(delete_vectors_by_user=AsyncMock(side_effect=[RuntimeError("down"), -1]))
    bot.vector_manager = SimpleNamespace(store=store)
    client = _client(bot, OWNER)
    url = f"/api/admin/users/{MEMBER}/memory"

    assert client.request("DELETE", url, json={"confirm": True}).status_code == 503
    memory.episodic.forget_user.assert_called_once()
    assert client.request("DELETE", url, json={"confirm": True}).status_code == 200


@pytest.mark.parametrize(
    ("bot", "expected"),
    [(_Bot(), {OPEN: "about open"}), (_Bot(in_guild=False), {}),
     (_Bot(administrator=True), {OPEN: "about open", STAFF: "about staff"})],
)
def test_summaries_only_come_from_channels_the_user_still_reads(
    memory: _Memory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot: Any, expected: dict
) -> None:
    path = tmp_path / "episodic.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE channel_memory_state (channel_id TEXT, last_summary_text TEXT)")
    connection.executemany(
        "INSERT INTO channel_memory_state VALUES (?, ?)",
        [(OPEN, "about open"), (STAFF, "about staff"), ("9999", "about a deleted channel")],
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(user, "_EPISODIC_DB", path)

    records = _client(bot, PLAIN).get("/api/user/memory/episodic").json()["records"]

    assert records[0]["channel_memories"] == expected


# ── Live logs ─────────────────────────────────────────────────────────


class _Socket:
    def __init__(self, stalled: bool = False) -> None:
        self.stalled, self.sent, self.closed = stalled, [], []

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        if self.stalled:
            await asyncio.Event().wait()
        self.sent.append(text)

    async def close(self, code: int = 1000) -> None:
        self.closed.append(code)


def test_a_filter_that_is_not_text_is_ignored() -> None:
    filters = {"guild_id": GUILD, "level": None}
    for update in ({"level": 5}, {"level": ["INFO"]}, "level", ["level"], 3):
        streamer_module._update_filter(filters, update, "level")
        assert filters["level"] is None
    streamer_module._update_filter(filters, {"level": "INFO"}, "level")
    assert filters["level"] == "INFO"


def test_a_client_that_stopped_reading_does_not_hold_up_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(streamer_module, "SEND_TIMEOUT_SECONDS", 0.05)

    async def run() -> None:
        streamer = streamer_module.LogStreamer()
        stalled, healthy = _Socket(stalled=True), _Socket()
        await streamer.connect(stalled)
        await streamer.connect(healthy)
        for number in range(3):
            await streamer.broadcast({"message": str(number)})
        assert [json.loads(text)["message"] for text in healthy.sent] == ["0", "1", "2"]
        assert stalled.closed == [1013]
        assert [socket for socket, _ in streamer._clients] == [healthy]

    asyncio.run(run())
