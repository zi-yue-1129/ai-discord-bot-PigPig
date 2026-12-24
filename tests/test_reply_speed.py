"""Reply speed and stability: prompt layout, history window, status edits, timeouts, cooldowns."""

import asyncio
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from llm import model_circuit_breaker as breaker_module
from llm.memory.short_term import ShortTermMemoryProvider
from llm.model_circuit_breaker import ModelCircuitBreaker
from llm.utils.model_call_timeout import ModelCallTimeoutMiddleware
from llm.utils.reply_context import insert_reply_context
from llm.utils.status_publisher import StatusPublisher


class _Clock:
    now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(breaker_module, "time", fake)
    return fake


def test_cooldown_grows_across_retries_until_a_success(clock):
    breaker = ModelCircuitBreaker()
    cooldowns = []
    for _ in range(3):
        breaker.record_failure("m", TimeoutError())
        cooldowns.append(breaker.get_status()["m"]["remaining_cooldown"])
        clock.now += cooldowns[-1]
        assert breaker.is_available("m")  # the cooldown is over, the count is kept
    assert cooldowns == [10.0, 20.0, 30.0]

    breaker.record_success("m")
    breaker.record_failure("m", TimeoutError())
    assert breaker.get_status()["m"]["remaining_cooldown"] == 10.0


def test_an_old_failure_is_forgotten_and_long_cooldowns_are_not_multiplied(clock):
    breaker = ModelCircuitBreaker()
    breaker.record_failure("m", TimeoutError())
    clock.now += 10.0 + breaker_module.FAILURE_MEMORY_SECONDS
    breaker.record_failure("m", TimeoutError())
    assert breaker.get_status()["m"]["consecutive_failures"] == 1

    breaker.record_failure("q", Exception("429 daily quota"))
    breaker.record_failure("q", Exception("429 daily quota"))
    assert breaker.get_status()["q"]["remaining_cooldown"] == 43200.0


def test_only_transient_failures_are_retried_when_everything_is_cooling_down(clock):
    breaker = ModelCircuitBreaker()
    breaker.record_failure("slow", TimeoutError())
    breaker.record_failure("spent", Exception("429 daily quota"))
    assert breaker.retry_anyway(["spent", "slow"]) == ["slow"]


def test_the_reply_context_goes_before_the_message_being_answered():
    history = [HumanMessage(content="old"), AIMessage(content="answer"), HumanMessage(content="new")]
    results = [HumanMessage(content="tool results")]
    built = insert_reply_context(history + results, "CONTEXT", len(history))
    assert [m.content for m in built][:2] == ["old", "answer"]
    assert built[2].content.endswith("CONTEXT")
    assert [m.content for m in built][3:] == ["new", "tool results"]
    assert insert_reply_context(history, "", 3) == history
    assert insert_reply_context([], "CONTEXT", 0)[0].content.endswith("CONTEXT")


def _messages(newest: int, count: int) -> List[SimpleNamespace]:
    """Newest first, like channel.history."""
    return [SimpleNamespace(id=i) for i in range(newest, max(newest - count, 0), -1)]


def test_the_history_start_stays_put_and_then_jumps():
    provider = ShortTermMemoryProvider(bot=None, limit=9)
    assert provider.trim_step == 3
    starts, sizes = [], []
    for newest in range(20, 40, 2):  # each turn adds the user's message and the reply
        window = provider._select_window(1, _messages(newest, 14))
        starts.append(window[-1].id)
        sizes.append(len(window))
        assert window[0].id == newest
    assert max(sizes) <= 9 and min(sizes) >= 6
    assert len(set(starts)) < len(starts) / 1.5


def test_a_busy_channel_and_an_older_message_get_a_fresh_window():
    provider = ShortTermMemoryProvider(bot=None, limit=9)
    provider._select_window(1, _messages(20, 14))
    assert [m.id for m in provider._select_window(1, _messages(200, 14))] == list(range(200, 194, -1))
    assert [m.id for m in provider._select_window(1, _messages(50, 14))] == list(range(50, 41, -1))


def test_trimming_can_be_switched_off():
    provider = ShortTermMemoryProvider(bot=None, limit=9, trim_step=0)
    for newest in (20, 22):
        assert [m.id for m in provider._select_window(1, _messages(newest, 14))] == list(range(newest, newest - 9, -1))


@pytest.mark.asyncio
async def test_status_edits_do_not_delay_the_model_and_never_land_after_the_reply():
    edits: List[str] = []
    release = asyncio.Event()

    async def edit(content, **kwargs):
        await release.wait()
        edits.append(content)

    status = StatusPublisher(SimpleNamespace(edit=edit))
    asked = []

    async def model():
        asked.append(True)
        yield "token"

    status.show("analyzing")
    stream = status.before_first_token(model())
    first = asyncio.ensure_future(stream.__anext__())
    await asyncio.sleep(0.01)
    assert asked and not first.done()  # the model was asked while the edit is still running
    release.set()
    assert await first == "token"
    assert edits == ["analyzing"]
    await stream.aclose()


class _SlowModel(GenericFakeChatModel):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(5)


@pytest.mark.asyncio
async def test_a_model_call_that_hangs_times_out():
    from langchain.agents import create_agent

    agent = create_agent(
        model=_SlowModel(messages=iter([])), tools=[], middleware=[ModelCallTimeoutMiddleware(0.05)]
    )
    with pytest.raises(TimeoutError):
        await agent.ainvoke({"messages": [HumanMessage(content="hi")]})


@pytest.mark.asyncio
async def test_first_token_timeout_and_swallowed_errors_are_reported(monkeypatch):
    from llm.utils import send_message as module

    monkeypatch.setattr(module.func, "report_error", AsyncMock())

    async def silent():
        await asyncio.sleep(5)
        yield None

    errors: List[Exception] = []
    placeholder = SimpleNamespace(edit=AsyncMock())
    message = SimpleNamespace(channel=SimpleNamespace(send=AsyncMock()), guild=None)
    await module.send_message(
        None, placeholder, message, silent(),
        inactivity_timeout=30, first_token_timeout=0.05, on_error=errors.append,
    )
    assert len(errors) == 1 and isinstance(errors[0], TimeoutError)


class _ToolModel(GenericFakeChatModel):
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


@pytest.mark.asyncio
async def test_handle_message_keeps_changing_context_out_of_the_system_prompt(monkeypatch):
    from llm import orchestrator as module

    info = _ToolModel(messages=iter([AIMessage(content="")]))
    reply = _ToolModel(messages=iter([AIMessage(content="<som> hello <eom>")]))
    reply.seen = []
    info.seen = []
    monkeypatch.setattr(
        module, "create_model_instance", lambda name, **kwargs: info if kwargs["role"] == "info" else reply
    )
    monkeypatch.setattr(module, "get_tools", lambda *args, **kwargs: [])
    monkeypatch.setattr(module, "build_music_context", AsyncMock(return_value=""))
    monkeypatch.setattr(module, "get_model_circuit_breaker", ModelCircuitBreaker)

    orchestrator = module.Orchestrator.__new__(module.Orchestrator)
    orchestrator.model_manager = SimpleNamespace(get_model_priority_list=lambda key: ["fake:model"])
    orchestrator.context_manager = SimpleNamespace(
        get_context=AsyncMock(return_value=("MEMORY AND TIME", [HumanMessage(content="what's up")]))
    )
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1, name="bot"), get_cog=lambda name: None, message_tracker=None
    )
    channel = MagicMock()
    channel.id = 0
    message = SimpleNamespace(
        channel=channel, guild=SimpleNamespace(id=2, me=None), author=SimpleNamespace(id=3)
    )
    shown: List[str] = []

    async def edit(content, **kwargs):
        shown.append(content)

    await orchestrator.handle_message(bot, SimpleNamespace(edit=edit), message, MagicMock())

    sent = reply.seen[0]
    assert isinstance(sent[0], SystemMessage) and "MEMORY AND TIME" not in sent[0].content
    assert sent[1].content.endswith("MEMORY AND TIME")
    assert sent[2].content == "what's up"
    assert shown[-1].strip() == "hello"
    assert shown[0].startswith("🔍")
