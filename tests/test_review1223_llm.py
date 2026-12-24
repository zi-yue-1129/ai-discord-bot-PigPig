"""Regression tests for the LLM core findings of the 2026-12-23 review."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

import addons.confirm as confirm
from llm.model_circuit_breaker import ErrorCategory, ModelCircuitBreaker

GUILD_ID = 42
ASKER = 3


# ------------------------------------------------------------------ orchestrator


class _Model(GenericFakeChatModel):
    """Answers with its scripted messages; an exception in the script is raised."""

    seen: list = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


def _script(*steps: Any) -> Any:
    for step in steps:
        if isinstance(step, Exception):
            raise step
        yield step


def _call(name: str, call_id: str = "c1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


async def _answer(monkeypatch: pytest.MonkeyPatch, info: Dict[str, Any], reply: Any, info_tools: list, reply_tools: list = ()) -> tuple:
    from llm import orchestrator as module

    breaker = ModelCircuitBreaker()
    monkeypatch.setattr(
        module, "create_model_instance", lambda name, **kwargs: info[name] if kwargs["role"] == "info" else reply
    )
    monkeypatch.setattr(
        module, "get_tools", lambda *args, agent_mode, **kwargs: list(info_tools if agent_mode == "info" else reply_tools)
    )
    monkeypatch.setattr(module, "build_music_context", AsyncMock(return_value=""))
    monkeypatch.setattr(module, "get_model_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(module.func, "report_error", AsyncMock())
    orchestrator = module.Orchestrator.__new__(module.Orchestrator)
    orchestrator.model_manager = SimpleNamespace(
        get_model_priority_list=lambda key: list(info) if key == "info_model" else ["reply:model"]
    )
    orchestrator.context_manager = SimpleNamespace(
        get_context=AsyncMock(return_value=("CONTEXT", [HumanMessage(content="play a song")]))
    )
    bot = SimpleNamespace(user=SimpleNamespace(id=1, name="bot"), get_cog=lambda name: None, message_tracker=None)
    channel = MagicMock()
    channel.id = 0
    message = SimpleNamespace(channel=channel, guild=SimpleNamespace(id=GUILD_ID, me=None), author=SimpleNamespace(id=ASKER))
    shown: List[str] = []

    async def edit(content: str, **kwargs: Any) -> None:
        shown.append(content)

    result = await orchestrator.handle_message(bot, SimpleNamespace(edit=edit), message, MagicMock())
    return result, shown, breaker


def _reply() -> _Model:
    return _Model(messages=iter([AIMessage(content="<som> done <eom>")]), seen=[])


@pytest.mark.asyncio
async def test_a_tool_that_raises_does_not_put_the_model_in_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    @tool
    async def broken() -> str:
        """Breaks."""
        raise AttributeError("'ThreadMember' object has no attribute 'bot'")

    reply = _reply()
    result, shown, breaker = await _answer(
        monkeypatch, {"a": _Model(messages=_script(_call("broken"), AIMessage(content="")), seen=[])}, reply, [broken]
    )

    assert shown[-1].strip() == "done"
    assert breaker.get_status() == {}
    assert result.tool_calls[0]["status"] == "error"
    assert "broken failed" in str(reply.seen[0])


@pytest.mark.asyncio
async def test_an_action_tool_that_raises_keeps_the_reply_and_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    @tool
    async def wave() -> str:
        """Breaks."""
        raise ValueError("no")

    reply = _Model(messages=iter([AIMessage(
        content="<som> done <eom>", tool_calls=[{"name": "wave", "args": {}, "id": "c1"}]
    )]), seen=[])
    _, shown, breaker = await _answer(
        monkeypatch, {"a": _Model(messages=iter([AIMessage(content="")]), seen=[])}, reply, [], [wave]
    )

    assert shown[-1].strip() == "done"
    assert breaker.get_status() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["b", "gemini-3-b"])
async def test_the_next_info_model_gets_the_results_instead_of_running_the_tool_again(
    monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    played: List[int] = []

    @tool
    async def play_music() -> str:
        """Plays."""
        played.append(1)
        return "now playing"

    fallback = _Model(messages=iter([AIMessage(content="")]), seen=[])
    reply = _reply()
    result, shown, breaker = await _answer(monkeypatch, {
        "a": _Model(messages=_script(_call("play_music"), RuntimeError("503")), seen=[]), second: fallback,
    }, reply, [play_music])

    assert played == [1]
    assert "now playing" in str(fallback.seen[0])
    assert "now playing" in str(reply.seen[0]) and shown[-1].strip() == "done"
    assert [(c["tool"], c["status"]) for c in result.tool_calls] == [("play_music", "ok")]
    assert list(breaker.get_status()) == ["a"]


@pytest.mark.asyncio
async def test_a_call_cut_off_by_a_timeout_is_carried_as_interrupted() -> None:
    from llm.orchestrator import ToolRoundsMiddleware

    rounds = ToolRoundsMiddleware()
    rounds.start_attempt(1)
    calls = [{"name": n, "args": {}, "id": n} for n in ("fast", "slow")]
    state = {"messages": [HumanMessage(content="hi"), AIMessage(content="", tool_calls=calls)]}

    async def fast(request: Any) -> ToolMessage:
        return ToolMessage(content="ok", name="fast", tool_call_id="fast")

    async def slow(request: Any) -> ToolMessage:
        await asyncio.sleep(5)
        raise AssertionError

    await rounds.awrap_tool_call(SimpleNamespace(tool_call=calls[0], state=state), fast)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(rounds.awrap_tool_call(SimpleNamespace(tool_call=calls[1], state=state), slow), 0.01)
    rounds.start_attempt(4)  # the next model called nothing yet

    asked, first, second = rounds.carried()
    assert [c["id"] for c in asked.tool_calls] == ["fast", "slow"]
    assert first.content == "ok" and second.status == "error" and "interrupted" in second.content


@pytest.mark.asyncio
async def test_rounds_that_reuse_a_call_id_keep_their_own_results() -> None:
    from llm.orchestrator import ToolRoundsMiddleware

    rounds = ToolRoundsMiddleware()
    rounds.start_attempt(1)
    messages: list = [HumanMessage(content="hi")]
    for name in ("one", "two"):
        messages = messages + [_call(name, "call_0")]
        result = ToolMessage(content=f"result {name}", name=name, tool_call_id="call_0")
        await rounds.awrap_tool_call(
            SimpleNamespace(tool_call=messages[-1].tool_calls[0], state={"messages": messages}), AsyncMock(return_value=result)
        )
        messages = messages + [result]

    assert [m.content for m in rounds.carried() if isinstance(m, ToolMessage)] == ["result one", "result two"]


# --------------------------------------------------------------- circuit breaker


@pytest.mark.parametrize("text", [
    "429 quota exceeded: 50 requests per day",
    "429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
])
def test_a_daily_quota_is_recognised(text: str) -> None:
    assert ModelCircuitBreaker().categorize_error(Exception(text)) is ErrorCategory.QUOTA_EXHAUSTED


def test_a_minute_limit_is_not_a_daily_quota() -> None:
    error = Exception("429 quota: GenerateRequestsPerMinutePerProject")
    assert ModelCircuitBreaker().categorize_error(error) is ErrorCategory.RATE_LIMITED


def test_models_that_failed_for_an_unknown_reason_are_tried_when_nothing_else_is_left() -> None:
    breaker = ModelCircuitBreaker()
    breaker.record_failure("odd", ValueError("strange"))
    breaker.record_failure("gone", Exception("404 not found"))

    assert breaker.retry_anyway(["odd", "gone"]) == ["odd"]


# ---------------------------------------------------------- server-wide memory search


def _channel(channel_id: int, public: bool = True, nsfw: bool = False, asker_reads: bool = True) -> Any:
    everyone = object()

    def permissions_for(who: Any) -> Any:
        allowed = public if who is everyone else asker_reads
        return SimpleNamespace(view_channel=allowed, read_message_history=allowed, manage_threads=False)

    return SimpleNamespace(
        id=channel_id, type=discord.ChannelType.text, permissions_for=permissions_for, overwrites={},
        guild=SimpleNamespace(default_role=everyone), is_nsfw=lambda: nsfw,
    )


@pytest.mark.asyncio
async def test_a_server_wide_search_only_tells_public_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    from llm.tools import episodic_memory as module

    channels = {c.id: c for c in (
        _channel(10), _channel(11, public=False), _channel(12, nsfw=True), _channel(13, asker_reads=False),
        _channel(7, public=False),
    )}
    fragments = [
        SimpleNamespace(content=f"memory-of-{key}", metadata={"channel_id": key} if key else {})
        for key in ("10", "11", "12", "13", "99", "7", "")
    ]
    store = SimpleNamespace(search=AsyncMock(return_value=fragments))
    provider = SimpleNamespace(generation=lambda channel_id: 0, remember=MagicMock())
    bot = SimpleNamespace(
        vector_manager=SimpleNamespace(store=store),
        orchestrator=SimpleNamespace(context_manager=SimpleNamespace(episodic_provider=provider)),
    )
    guild = SimpleNamespace(id=GUILD_ID, get_channel_or_thread=channels.get)
    message = SimpleNamespace(channel=channels[7], guild=guild, author=SimpleNamespace(id=ASKER))
    monkeypatch.setattr(module, "hidden_in_guild_async", AsyncMock(return_value=set()))
    (search,) = module.EpisodicMemoryTools(SimpleNamespace(bot=bot, message=message, logger=None)).get_tools()

    answer = await search.ainvoke({"vector_query": "secrets", "global_search": True})

    told = [f.content for f in fragments if f"Summary: {f.content}" in answer.splitlines()]
    assert told == ["memory-of-10", "memory-of-7"]
    assert [f.content for f in provider.remember.call_args.args[1]] == told


# ----------------------------------------------------------------------- questions


class _Channel:
    def __init__(self) -> None:
        self.id = 7
        self.sent: List[tuple] = []

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append((content, kwargs))
        return SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())


def _runtime(cog: Any, admin: bool = False, members: Optional[dict] = None) -> Any:
    author = SimpleNamespace(id=ASKER, name="asker", guild_permissions=SimpleNamespace(administrator=admin))
    known = {ASKER: author} if members is None else members
    guild = SimpleNamespace(id=GUILD_ID, get_member=known.get)
    bot = SimpleNamespace(get_cog=lambda name: cog if name == "UserDataCog" else None)
    quiet = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None, debug=lambda *a, **k: None)
    return SimpleNamespace(bot=bot, logger=quiet, message=SimpleNamespace(author=author, guild=guild, channel=_Channel()))


def _knowledge_cog() -> Any:
    return SimpleNamespace(
        _save_knowledge_data=AsyncMock(return_value="saved"), _clear_knowledge_data=AsyncMock(return_value="cleared")
    )


_KNOWLEDGE = [
    ("update_guild_knowledge", {"new_information": "a fact"}), ("update_channel_knowledge", {"new_information": "a fact"}),
    ("clear_guild_knowledge", {}), ("clear_channel_knowledge", {}),
]


def _tools(module_tools: list) -> Dict[str, Any]:
    return {t.name: t for t in module_tools}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", _KNOWLEDGE)
async def test_a_member_who_is_no_administrator_cannot_change_knowledge(name: str, args: dict) -> None:
    from llm.tools.knowledge import get_tools

    cog = _knowledge_cog()
    runtime = _runtime(cog)

    assert "administrator" in await _tools(get_tools(runtime))[name].ainvoke(args)
    assert runtime.message.channel.sent == []
    assert not cog._save_knowledge_data.called and not cog._clear_knowledge_data.called


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", _KNOWLEDGE)
async def test_an_administrators_knowledge_change_waits_for_their_press(name: str, args: dict) -> None:
    from llm.tools.knowledge import get_tools

    cog = _knowledge_cog()
    runtime = _runtime(cog, admin=True)
    await _tools(get_tools(runtime))[name].ainvoke(args)
    calls = cog._save_knowledge_data if "update" in name else cog._clear_knowledge_data
    (content, kwargs), = runtime.message.channel.sent

    assert not calls.called and kwargs["view"].owner_id == ASKER
    assert all(value in content for value in args.values())
    await kwargs["view"].on_confirm()
    calls.assert_awaited_once()
    assert calls.call_args.kwargs["target_type"] == ("guild" if "guild" in name else "channel")


@pytest.mark.asyncio
async def test_a_former_administrator_cannot_confirm_anymore() -> None:
    from llm.tools.knowledge import get_tools

    cog = _knowledge_cog()
    runtime = _runtime(cog, admin=True)
    await _tools(get_tools(runtime))["clear_guild_knowledge"].ainvoke({})
    runtime.message.author.guild_permissions.administrator = False

    await runtime.message.channel.sent[0][1]["view"].on_confirm()

    assert not cog._clear_knowledge_data.called


@pytest.mark.asyncio
async def test_two_facts_of_one_message_are_both_asked() -> None:
    from llm.tools.knowledge import get_tools

    runtime = _runtime(_knowledge_cog(), admin=True)
    update = _tools(get_tools(runtime))["update_guild_knowledge"]
    await update.ainvoke({"new_information": "one"})
    await update.ainvoke({"new_information": "two"})

    assert [kwargs["view"].done for _, kwargs in runtime.message.channel.sent] == [False, False]


@pytest.mark.asyncio
async def test_clearing_ones_memory_waits_for_the_button() -> None:
    from llm.tools.user_data import UserMemoryTools

    cog = SimpleNamespace(_clear_user_data=AsyncMock(return_value="gone"))
    runtime = _runtime(cog)
    await _tools(UserMemoryTools(runtime).get_tools())["clear_user_memory"].ainvoke({"user_id": 999})
    view = runtime.message.channel.sent[0][1]["view"]

    assert not cog._clear_user_data.called and view.owner_id == ASKER
    assert await view.on_confirm() == "gone"
    assert cog._clear_user_data.call_args.args[0] == str(ASKER), "only ever the asker's own memory"


@pytest.mark.asyncio
async def test_a_cut_text_is_attached_in_full_until_the_question_is_closed() -> None:
    channel = _Channel()
    view = confirm.ConfirmView(1, lambda key: key, AsyncMock(return_value="ok"))
    await confirm.ask(channel, "start…", view, full_text="the hidden rest")

    assert channel.sent[0][1]["file"].fp.read() == b"the hidden rest"
    await view.on_timeout()
    view.message.edit.assert_awaited_once_with(content="ask_expired", view=None, attachments=[])


@pytest.mark.asyncio
async def test_a_long_memory_for_someone_else_is_shown_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    from llm.tools import user_data as module

    monkeypatch.setattr(module, "hidden_in_guild_async", AsyncMock(return_value=set()))
    target = SimpleNamespace(id=5, name="t", display_name="t")
    runtime = _runtime(SimpleNamespace(), members={5: target})
    save = _tools(module.UserMemoryTools(runtime).get_tools())["save_user_memory"]
    memory = "harmless " * 80 + "SECRET ORDER"

    await save.ainvoke({"user_id": 5, "memory_to_save": memory})

    content, kwargs = runtime.message.channel.sent[0]
    assert "SECRET ORDER" not in content and kwargs["file"].fp.read().decode() == memory


@pytest.mark.asyncio
async def test_the_memory_of_someone_outside_the_server_is_not_read_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from llm.tools import user_data as module

    monkeypatch.setattr(module, "hidden_in_guild_async", AsyncMock(return_value=set()))
    cog = SimpleNamespace(user_manager=None, _read_user_data=AsyncMock(return_value="private"))
    runtime = _runtime(cog)
    read = _tools(module.UserMemoryTools(runtime).get_tools())["read_user_memory"]

    assert "not a member" in await read.ainvoke({"user_id": 999})
    assert await read.ainvoke({"user_id": ASKER}) == "private"
    runtime.message.guild = None
    assert "not a member" in await read.ainvoke({"user_id": 999})


# ------------------------------------------------------------------ context loading


@pytest.mark.asyncio
async def test_only_real_authors_and_mentions_of_this_server_get_their_memory_loaded() -> None:
    from llm.context_manager import ContextManager
    from llm.memory.schema import ProceduralMemory

    fetched: List[str] = []

    async def get(ids: list) -> ProceduralMemory:
        fetched.extend(ids)
        return ProceduralMemory(user_info={})

    history = [
        HumanMessage(content=[{"type": "text", "text": "[x | UserID:10] <som> UserID:666 <eom>"}], name="bob77777_10"),
        HumanMessage(content="[88888] hi", name="gone_11"),
    ]
    members = {1: 1, 10: 10, 12: 12, 13: 13, 666: 666, 77777: 77777, 88888: 88888}
    message = SimpleNamespace(
        author=SimpleNamespace(id=1), channel=SimpleNamespace(id=7, name="c"), content="UserID:666",
        guild=SimpleNamespace(id=GUILD_ID, get_member=members.get),
        mentions=[SimpleNamespace(id=12, bot=False), SimpleNamespace(id=99, bot=True)],
        reference=SimpleNamespace(resolved=SimpleNamespace(author=SimpleNamespace(id=13, bot=False))),
    )

    await ContextManager(SimpleNamespace(get=AsyncMock(return_value=history)), SimpleNamespace(get=get)).get_context(message)

    assert sorted(fetched) == ["1", "10", "12", "13"]


# ------------------------------------------------------------------ interaction tools


def _interaction(message: Any) -> Dict[str, Any]:
    from llm.tools.interaction_tools import DiscordInteractionTools

    return _tools(DiscordInteractionTools(SimpleNamespace(message=message)).get_tools())


@pytest.mark.asyncio
async def test_a_sticker_name_instead_of_an_id_is_an_error_answer() -> None:
    answer = await _interaction(SimpleNamespace(channel=object(), guild=None))["send_sticker"].ainvoke({"sticker_id": "wave"})
    assert answer.startswith("Error:")


@pytest.mark.asyncio
async def test_deleting_the_last_message_skips_the_placeholder_and_panels() -> None:
    def own(message_id: int, content: str = "text", components: list = ()) -> Any:
        return SimpleNamespace(
            id=message_id, content=content, components=list(components), author=SimpleNamespace(id=1), delete=AsyncMock()
        )

    placeholder, other_reply, panel, answer = own(100, "🧠"), own(40, "..."), own(30, components=["button"]), own(20)
    everything = [placeholder, other_reply, panel, answer]

    async def history(limit: int, before: Any = None) -> Any:
        for item in everything:
            if before is None or item.id < before.id:
                yield item

    message = SimpleNamespace(
        id=50, channel=SimpleNamespace(history=history), guild=SimpleNamespace(me=SimpleNamespace(id=1))
    )

    await _interaction(message)["delete_own_last_message"].ainvoke({})

    assert [item.delete.called for item in everything] == [False, False, False, True]


def test_who_is_here_works_in_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    from llm.tools.user_activity import UserActivityTools

    monkeypatch.setattr("llm.tools.user_stats.hidden_member_ids", lambda runtime, guild_id: set())
    online = discord.Status.online
    members = {
        5: SimpleNamespace(id=5, bot=False, status=online, display_name="Ann"),
        6: SimpleNamespace(id=6, bot=True, status=online, display_name="Robot"),
    }
    guild = SimpleNamespace(id=GUILD_ID, get_member=members.get)
    thread = MagicMock(spec=discord.Thread)
    thread.name, thread.guild = "t", guild
    thread.members = [SimpleNamespace(id=5), SimpleNamespace(id=6), SimpleNamespace(id=9)]
    (tool_,) = UserActivityTools(SimpleNamespace(message=SimpleNamespace(channel=thread, guild=guild))).get_tools()

    answer = tool_.invoke({})

    assert "Ann" in answer and "Robot" not in answer


# --------------------------------------------------------------------- translations


@pytest.mark.parametrize("language", ["zh_TW", "zh_CN", "ja_JP", "en_US"])
def test_the_questions_are_translated(language: str) -> None:
    path = Path(__file__).resolve().parents[1] / "translations" / language / "commands" / "userdata.json"
    texts = json.loads(path.read_text(encoding="utf-8"))["userdata"]["ai_confirm"]

    assert set(texts) == set(confirm._MEMBER_FALLBACK)
    for key, english in confirm._MEMBER_FALLBACK.items():
        assert ("{member}" in texts[key]) == ("{member}" in english)
