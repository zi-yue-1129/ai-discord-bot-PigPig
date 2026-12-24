"""Dashboard fixes from the 2026-12-23 review: access checks, limits, config safety, stale bot caches."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import discord
import httpx
import pytest
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from cogs.channel_manager import ChannelManager
from cogs.memory.db.connection import DatabaseConnection
from cogs.memory.db.procedural_storage import ProceduralStorage
from cogs.memory.users.manager import SQLiteUserManager
from cogs.system_prompt.exceptions import ConfigurationError
from cogs.system_prompt.manager import SystemPromptManager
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


@pytest.mark.parametrize("suffix", ["prompt", "prompt/effective", "prompt/modules"])
def test_a_former_member_cannot_read_server_prompts(guild_dir: Path, suffix: str) -> None:
    """A membership claim must not expose prompt configuration after leaving."""
    client = _client(_Bot(in_guild=False), PLAIN)
    assert client.get(f"/api/guild/{GUILD}/{suffix}").status_code == 403


@pytest.mark.parametrize("private_thread", [False, True])
def test_channel_prompts_require_history_access(guild_dir: Path, private_thread: bool) -> None:
    """Reject channels without history permission and private threads without membership."""
    bot = _Bot()
    channel = bot.get_channel(int(OPEN))
    channel.type = discord.ChannelType.private_thread if private_thread else discord.ChannelType.text
    channel.members = []
    channel.permissions_for = lambda member: SimpleNamespace(
        read_messages=True, view_channel=True, read_message_history=private_thread, manage_threads=False
    )
    client = _client(bot, PLAIN)
    for suffix in ("prompt", "prompt/modules"):
        assert client.get(f"/api/guild/{GUILD}/channels/{OPEN}/{suffix}").status_code == 403


@pytest.mark.asyncio
async def test_admin_permission_is_rechecked_after_receiving_body(guild_dir: Path) -> None:
    """An administrator who loses the role during a slow upload cannot save settings."""
    bot = _Bot(administrator=True)
    app = FastAPI()
    app.state.bot = bot

    async def receive() -> dict[str, Any]:
        """Revoke administrator as the body arrives."""
        bot.member.guild_permissions.administrator = False
        return {"type": "http.request", "body": b'{"channel_mode":"disabled"}', "more_body": False}

    request = Request({"type": "http", "app": app}, receive=receive)
    with pytest.raises(HTTPException) as denied:
        await guild.update_channel(GUILD, OPEN, request, ADMIN)
    assert denied.value.status_code == 403
    assert not (guild_dir / f"{GUILD}.json").exists()


@pytest.mark.parametrize(
    ("file", "change"),
    [
        ("memory", {"short_term_limit": 0}),
        ("memory", {"short_term_limit": "15"}),
        ("memory", {"short_term_trim_step": "invalid"}),
        ("memory", {"procedural_max_cache_size": -1}),
        ("memory", {"processing_concurrency": -1}),
        ("memory", {"procedural_data_path": None}),
        ("base", {"ipc_server": None}),
        ("base", {"auto_response": ["invalid"]}),
        ("base", {"dashboard": {"cors_origins": ["https://"]}}),
    ],
)
def test_config_rejects_values_that_fail_after_loading(config_dir: Path, file: str, change: dict) -> None:
    """Reject settings that load into config objects but fail in startup consumers."""
    test_a_config_the_bot_could_not_run_with_is_refused(config_dir, file, change)


def test_a_nonmapping_yaml_file_cannot_be_replaced(config_dir: Path) -> None:
    """Keep a damaged settings file intact for recovery."""
    path = config_dir / "base.yaml"
    path.write_text("- damaged\n", encoding="utf-8")
    response = _client(_Bot(), OWNER).put("/api/admin/config/base", json={"config": {"prefix": "!"}})
    assert response.status_code == 500
    assert path.read_text(encoding="utf-8") == "- damaged\n"


@pytest.mark.parametrize("policy", [{"mode": "whitelist", "whitelist": OPEN}, {"channel_modes": {OPEN: "typo"}}])
def test_malformed_channel_policy_fails_closed(tmp_path: Path, policy: dict) -> None:
    """A valid JSON document with a damaged permission policy must not permit replies."""
    (tmp_path / f"{GUILD}.json").write_text(json.dumps(policy), encoding="utf-8")
    assert _manager(tmp_path).is_allowed_channel(SimpleNamespace(id=int(OPEN)), GUILD)[0] is False


def test_unreadable_file_does_not_look_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An inaccessible configuration must never be replaced with unrestricted defaults."""
    manager = _manager(tmp_path)
    monkeypatch.setattr("cogs.channel_manager.os.path.getmtime", MagicMock(side_effect=PermissionError("denied")))
    assert manager.is_allowed_channel(SimpleNamespace(id=int(OPEN)), GUILD)[0] is False


def test_atomic_write_does_not_clobber_another_writers_temporary_file(tmp_path: Path) -> None:
    """Independent atomic writes must have independent temporary paths."""
    path = tmp_path / "config.json"
    other_writer = tmp_path / "config.json.tmp"
    other_writer.write_text("another writer", encoding="utf-8")
    write_json_atomic(path, {"mode": "whitelist"})
    assert other_writer.read_text(encoding="utf-8") == "another writer"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mode": "whitelist"}


def test_prompt_manager_cannot_replace_corrupt_channel_policy(tmp_path: Path) -> None:
    """The Discord prompt writer shares the dashboard's permission policy file."""
    path = tmp_path / f"{GUILD}.json"
    path.write_text('{"mode":', encoding="utf-8")
    manager = SystemPromptManager.__new__(SystemPromptManager)
    manager.data_dir = tmp_path
    manager.logger = MagicMock()

    async def load() -> None:
        """Read through the real prompt manager in an async context."""
        manager._load_guild_config(GUILD)

    with pytest.raises(ConfigurationError):
        asyncio.run(load())
    assert path.read_text(encoding="utf-8") == '{"mode":'


@pytest.mark.parametrize("route", [f"/api/guild/{GUILD}/channels/{OPEN}", f"/api/guild/{GUILD}/prompt", "/api/admin/config/base"])
def test_privileged_json_writes_also_have_body_limits(guild_dir: Path, config_dir: Path, route: str) -> None:
    """Apply a body cap to authenticated configuration writes as well as login."""
    response = _client(_Bot(), OWNER).put(route, json={"config": {"prefix": "x" * 100_000}})
    assert response.status_code == 413


def test_frontend_oauth_exchange_requires_valid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing, tampered or wrong-origin state is refused before contacting Discord."""
    client = _client(_Bot())
    called = MagicMock(side_effect=AssertionError("Discord must not be called"))
    monkeypatch.setattr(discord_oauth.httpx, "AsyncClient", called)
    body = {"code": "test-code", "redirect_uri": "http://localhost:5173/callback"}
    assert client.post("/auth/discord/exchange", json=body).status_code == 400
    url = client.get("/auth/discord/authorize-url", params={"origin": "http://localhost:5173"}).json()["url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    assert state
    assert client.post("/auth/discord/exchange", json={**body, "state": state + "x"}).status_code == 400
    assert client.post("/auth/discord/exchange", json={**body, "state": state, "redirect_uri": "https://elsewhere.invalid/callback"}).status_code == 400
    called.assert_not_called()


def test_frontend_oauth_valid_state_still_exchanges_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A legitimate frontend login still exchanges its code and gets an access token."""
    client = _client(_Bot())
    url = client.get("/auth/discord/authorize-url", params={"origin": "http://localhost:5173"}).json()["url"]
    params = parse_qs(urlsplit(url).query)
    discord_client = AsyncMock()
    discord_client.post.return_value = httpx.Response(200, json={"access_token": "discord-test-token"})
    discord_client.get.side_effect = [httpx.Response(200, json={"id": MEMBER}), httpx.Response(200, json=[{"id": GUILD}])]
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=discord_client)
    context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(discord_oauth.httpx, "AsyncClient", MagicMock(return_value=context))
    monkeypatch.setattr(discord_oauth, "create_refresh_token", lambda user_id: "test-refresh-token")
    response = client.post("/auth/discord/exchange", json={"code": "test-code", "redirect_uri": params["redirect_uri"][0], "state": params["state"][0]})
    assert response.status_code == 200, response.text
    assert response.json()["user"]["id"] == MEMBER
    discord_client.post.assert_awaited_once()


def test_empty_cors_origins_uses_the_same_default_for_login_and_cors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Older empty origin lists still allow the default development frontend to log in."""
    from dashboard import main

    monkeypatch.setattr(discord_oauth.base_config, "dashboard", {"cors_origins": []})
    monkeypatch.setattr(main.base_config, "version", "1.0.0")
    from addons.settings import memory_config
    monkeypatch.setattr(memory_config, "enabled", False)
    bot = _Bot()
    bot.stats_collector = None
    response = TestClient(main.create_app(bot)).get("/auth/discord/authorize-url", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert parse_qs(urlsplit(response.json()["url"]).query)["redirect_uri"] == ["http://localhost:5173/callback"]


def test_personal_stats_do_not_reveal_revoked_channel_names() -> None:
    """The user's historic statistics cannot resolve current names of hidden channels."""
    bot = _Bot()
    client = _client(bot, PLAIN)
    client.app.state.stats_collector = SimpleNamespace(get_user_stats=AsyncMock(return_value={
        "channel_breakdown": [{"guild_id": GUILD, "channel_id": OPEN}, {"guild_id": GUILD, "channel_id": STAFF}]
    }))
    response = client.get("/api/user/stats")
    assert response.status_code == 200
    assert [entry["channel_name"] for entry in response.json()["channel_breakdown"]] == ["open"]


def test_legacy_episodic_channel_names_are_filtered(memory: _Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy name-keyed top channel counts must respect current channel visibility too."""
    path = user._PROCEDURAL_DB
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE user_stats SET top_channels = ?", (json.dumps({"open": 3, "staff-secret": 2}),))
    monkeypatch.setattr(user, "_EPISODIC_DB", path.parent / "missing.db")
    response = _client(_Bot(), PLAIN).get("/api/user/memory/episodic")
    assert response.status_code == 200
    assert response.json()["records"][0]["top_channels"] == {"open": 3}


def test_nonstring_personal_memory_is_refused(memory: _Memory) -> None:
    """Accept text memory fields only, including when the malformed input is short."""
    bot = _Bot()
    memory.attach(bot)
    response = _client(bot, PLAIN).put("/api/user/memory/procedural", json={"procedural_memory": {"text": "x"}})
    assert response.status_code == 400
    assert memory.seen_by_bot().procedural_memory == "SECRET pref"


def test_nonstring_log_level_does_not_interrupt_later_logs() -> None:
    """A malformed record must not crash a broadcast to filtered owner clients."""
    async def run() -> None:
        streamer = streamer_module.LogStreamer()
        socket = _Socket()
        await streamer.connect(socket, {"level": "INFO"})
        await streamer.broadcast({"level": 12, "message": "invalid level"})
        await streamer.broadcast({"level": "INFO", "message": "follow-up"})
        assert [json.loads(text)["message"] for text in socket.sent] == ["follow-up"]

    asyncio.run(run())


def test_a_hidden_category_name_is_not_returned(guild_dir: Path) -> None:
    """A visible channel may belong to a category whose name is private."""
    bot = _Bot()
    bot.get_channel(int(OPEN)).category = bot._channel("1234", "hidden category", False)
    response = _client(bot, PLAIN).get(f"/api/guild/{GUILD}/channels")
    assert response.status_code == 200
    assert response.json()["channels"][0]["category"] is None


def test_channel_memory_rechecks_permission_after_database_read(guild_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not return retrieved channel memory if its viewer lost access during the read."""
    path = guild_dir / "episodic.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE channel_memory_state (channel_id TEXT, last_summary_text TEXT)")
        connection.execute("INSERT INTO channel_memory_state VALUES (?, ?)", (OPEN, "private summary"))
    monkeypatch.setattr(guild, "_EPISODIC_DB", path)
    monkeypatch.setattr(guild, "_PROCEDURAL_DB", guild_dir / "missing.db")
    bot = _Bot()
    channel = bot.get_channel(int(OPEN))
    allowed = SimpleNamespace(view_channel=True, read_messages=True, read_message_history=True)
    denied = SimpleNamespace(view_channel=False, read_messages=False, read_message_history=False)
    channel.permissions_for = MagicMock(side_effect=[allowed, denied])
    response = _client(bot, PLAIN).get(f"/api/guild/{GUILD}/channels/{OPEN}/memory")
    assert response.status_code == 403
    assert "private summary" not in response.text


def test_prompt_manager_reads_legacy_server_modules(tmp_path: Path) -> None:
    """Existing dashboard overrides are available to the bot before an administrator edits them."""
    config = {
        "system_prompts": {
            "enabled": True,
            "modules": {"identity": "legacy identity", "interaction": "legacy interaction"},
            "server_level": {"modules": {"interaction": "current interaction"}},
        },
    }
    (tmp_path / f"{GUILD}.json").write_text(json.dumps(config), encoding="utf-8")
    manager = SystemPromptManager.__new__(SystemPromptManager)
    manager.data_dir = tmp_path
    manager.logger = MagicMock()
    loaded = manager._load_guild_config(GUILD)["system_prompts"]
    assert loaded["server_level"]["modules"] == {"identity": "legacy identity", "interaction": "current interaction"}
    assert "modules" not in loaded


@pytest.mark.parametrize("simple_request", [True, False])
def test_oauth_exchange_cannot_set_a_session_from_another_origin(
    monkeypatch: pytest.MonkeyPatch, simple_request: bool
) -> None:
    """A foreign website cannot submit its own login state into another browser's session."""
    client = _client(_Bot())
    url = client.get("/auth/discord/authorize-url", params={"origin": "http://localhost:5173"}).json()["url"]
    params = parse_qs(urlsplit(url).query)
    body = {"code": "test-code", "redirect_uri": params["redirect_uri"][0], "state": params["state"][0]}
    called = MagicMock(side_effect=AssertionError("Discord must not be called"))
    monkeypatch.setattr(discord_oauth.httpx, "AsyncClient", called)
    headers = {"Origin": "https://foreign.invalid"}
    if simple_request:
        headers["Content-Type"] = "text/plain"
        response = client.post("/auth/discord/exchange", content=json.dumps(body), headers=headers)
    else:
        response = client.post("/auth/discord/exchange", json=body, headers=headers)
    assert response.status_code == 403
    called.assert_not_called()


def test_prompt_writer_failed_serialization_preserves_the_policy(tmp_path: Path) -> None:
    """A failed prompt save reports a configuration error and leaves policy intact."""
    path = tmp_path / f"{GUILD}.json"
    policy = {"mode": "whitelist", "whitelist": [OPEN]}
    path.write_text(json.dumps(policy), encoding="utf-8")
    manager = SystemPromptManager.__new__(SystemPromptManager)
    manager.data_dir = tmp_path
    manager.logger = MagicMock()
    manager.bot = SimpleNamespace(get_cog=lambda name: None)
    with pytest.raises(ConfigurationError):
        manager._save_guild_config(GUILD, {**policy, "system_prompts": {"prompt": object()}})
    assert json.loads(path.read_text(encoding="utf-8")) == policy
    assert list(tmp_path.iterdir()) == [path]
