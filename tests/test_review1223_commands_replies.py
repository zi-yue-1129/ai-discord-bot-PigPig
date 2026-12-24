"""Regression tests: long replies, edited questions, forwards, SIGTERM and the dashboard port."""
import asyncio
import signal
import socket
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import discord
import pytest
from langchain_core.messages import AIMessageChunk

import bot as bot_module
from bot import PigPig, run_answer
from llm.utils import send_message as sm
from llm.utils.repetition_guard import MAX_REPLY_CHARS
from test_chat_quota_paths import BOT_ID, _Channel, _Message, _bot, _edited

pytestmark = pytest.mark.asyncio


class _Sent:
    def __init__(self, content="..."):
        self.content, self.deleted = content, False

    async def edit(self, *, content, **kwargs):
        assert len(content) <= 2000
        self.content = content

    async def delete(self):
        self.deleted = True


def _place():
    sent = []

    async def send(content, **kwargs):
        assert len(content) <= 2000
        sent.append(_Sent(content))
        return sent[-1]

    return SimpleNamespace(id=5, guild=None, channel=SimpleNamespace(send=send)), sent


async def _stream(chunks, error=None):
    for chunk in chunks:
        yield AIMessageChunk(content=chunk), {"langgraph_node": "model"}
    if error is not None:
        raise error


def _words(start, end):
    """Text that never repeats, or the repetition guard would cut it."""
    return "".join(f"{n}{chr(0x4E00 + n * 7 % 5000)} " for n in range(start, end))


@pytest.mark.parametrize("chunks", [
    # Exercise several continuations within the existing 6000-character reply cap.
    ["<som>" + _words(1000, 2000) + "<eom>"],
    ["<som>", _words(1000, 1250), _words(1250, 1700), _words(1700, 1850), "<eom>"],
])
async def test_a_long_chunk_is_split_and_nothing_is_lost(chunks: list[str]) -> None:
    """Preserve long replies within the safety cap across multiple Discord messages."""
    message, sent = _place()
    first = _Sent()
    remembered = {}
    bot = SimpleNamespace(remember_continuations=remembered.__setitem__)

    await sm.send_message(bot, first, message, _stream(chunks), update_interval=0, raise_exception=True)

    shown = "".join(m.content for m in [first, *sent])
    expected = "".join(chunks).replace("<som>", "").replace("<eom>", "")
    assert shown.replace(" ", "") == expected.replace(" ", "")
    assert remembered == {5: sent}


async def test_a_failed_reply_removes_its_extra_messages() -> None:
    """A retry reuses the original reply after deleting failed continuations."""
    message, sent = _place()
    first = _Sent()
    with pytest.raises(RuntimeError):
        await sm.send_message(
            SimpleNamespace(), first, message,
            _stream(["<som>" + _words(1000, 1250), _words(1250, 1500)], RuntimeError("gone")),
            update_interval=0, raise_exception=True,
        )
    await sm.send_message(SimpleNamespace(), first, message, _stream(["<som>replacement<eom>"]),
                          update_interval=0, raise_exception=True)
    assert sent and all(m.deleted for m in sent)
    assert first.content == "replacement"


async def test_long_reply_without_markers_is_preserved() -> None:
    """The marker fallback must also split long responses without losing their tail."""
    message, sent = _place()
    first = _Sent()
    original = _words(1000, 1700)
    await sm.send_message(SimpleNamespace(), first, message, _stream([original]), update_interval=0, raise_exception=True)
    assert "".join(m.content for m in [first, *sent]).replace(" ", "") == original.replace(" ", "")


async def test_single_oversized_chunk_respects_reply_cap() -> None:
    """Even one large model chunk keeps its prefix within the total reply safety cap."""
    message, sent = _place()
    first = _Sent()
    original = _words(1000, 2100)
    await sm.send_message(SimpleNamespace(), first, message, _stream(["<som>" + original + "<eom>"]),
                          update_interval=0, raise_exception=True)
    assert "".join(m.content for m in [first, *sent]) == original[:MAX_REPLY_CHARS - 1] + "…"


async def test_long_reply_hides_tool_text_across_split_boundary() -> None:
    """A written tool invocation spanning the split never reaches Discord."""
    message, sent = _place()
    first = _Sent()
    prefix, suffix = _words(1000, 1315), _words(1315, 1700)
    await sm.send_message(SimpleNamespace(), first, message,
                          _stream(["<som>" + prefix + "[internal_tool: secret]" + suffix + "<eom>"]),
                          tools=[SimpleNamespace(name="internal_tool")], update_interval=0, raise_exception=True)
    assert "".join(m.content for m in [first, *sent]).replace(" ", "") == (prefix + suffix).replace(" ", "")


async def test_failed_continuation_send_is_propagated() -> None:
    """A failed Discord continuation must trigger the caller's fallback."""
    message, _ = _place()

    async def fail(**kwargs: object) -> None:
        raise RuntimeError("continuation failed")

    message.channel.send = fail
    with pytest.raises(RuntimeError, match="continuation failed"):
        await sm.send_message(SimpleNamespace(), _Sent(), message, _stream(["<som>" + _words(1000, 1700)]),
                              update_interval=0, raise_exception=True)


async def test_rapid_edits_wait_for_original_answer_cleanup() -> None:
    """A third edit cannot cancel the wait for the original answer to stop."""
    bot = SimpleNamespace()
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events = []

    async def first_answer() -> None:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            events.append("cleaned")

    async def second_answer() -> None:
        events.append("second")

    async def third_answer() -> None:
        events.append("third")

    first = asyncio.create_task(run_answer(bot, 1, first_answer))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(run_answer(bot, 1, second_answer))
    await asyncio.wait_for(cleaning.wait(), 2)
    third = asyncio.create_task(run_answer(bot, 1, third_answer))
    try:
        await asyncio.sleep(0.05)
        assert events == []
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second, third), 2)
    assert events == ["cleaned", "third"]


async def test_a_second_answer_stops_the_first():
    bot, events = SimpleNamespace(), []

    async def slow():
        try:
            await asyncio.sleep(30)
            events.append("first finished")
        finally:
            events.append("first stopped")

    async def quick():
        events.append("second")

    first = asyncio.create_task(run_answer(bot, 1, slow))
    await asyncio.sleep(0.01)
    assert await run_answer(bot, 1, quick) is True
    assert await first is False
    assert events == ["first stopped", "second"] and bot.running_answers == {}


async def test_edit_event_stops_in_progress_message_answer() -> None:
    """A real message edit replaces an in-progress answer before calling the model again."""
    fake = _receiving(_bot("unrestricted", chat_limit=10))
    fake.get_cog("ChannelManager").record_bot_reply = lambda *args: None
    channel = _Channel()
    original, edited = _edited(channel), _Message(channel)
    started, stopped = asyncio.Event(), asyncio.Event()
    events = []

    async def model(bot: object, reply: object, message: _Message, logger: object, **kwargs: object) -> None:
        if message is original:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
                events.append("original stopped")
        else:
            events.append("edited started")

    fake.orchestrator.handle_message = model
    answering = asyncio.create_task(PigPig.on_message(fake, original))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(PigPig.on_message_edit(fake, original, edited), 2)
        assert stopped.is_set()
        assert events == ["original stopped", "edited started"]
    finally:
        answering.cancel()
        await asyncio.gather(answering, return_exceptions=True)


async def test_an_error_of_the_answer_is_raised():
    async def fail():
        raise ValueError("x")

    with pytest.raises(ValueError):
        await run_answer(SimpleNamespace(), 1, fail)


async def test_a_re_answer_removes_the_extra_messages_of_the_old_one():
    fake = _bot("unrestricted", chat_limit=10)
    extra = _Sent()
    fake._continuations = {5: [extra]}
    channel = _Channel()
    after = _Message(channel)
    after.id = 5
    await PigPig.on_message_edit(fake, _edited(channel), after)
    assert extra.deleted and len(fake.handled) == 1


async def test_story_edits_have_the_same_cap():
    fake = _bot("story", chat_limit=100)
    channel = _Channel()
    for _ in range(6):
        await PigPig.on_message_edit(fake, _edited(channel), _Message(channel))
    assert len(fake.story.turns) == 3


def _receiving(fake):
    async def nothing(message):
        return None

    fake.message_tracker, fake.process_commands = None, nothing
    fake.setup_logger_for_guild = lambda guild_id: None
    fake.loggers = {"7": fake.get_logger_for_guild("7")}
    return fake


@pytest.mark.parametrize(("kind", "answers"), [("forward", 0), ("default", 1)])
async def test_only_a_reply_to_the_bot_is_answered_not_a_forward(monkeypatch, kind, answers):
    class _Quoted:
        author = SimpleNamespace(id=BOT_ID)

    monkeypatch.setattr(bot_module.discord, "Message", _Quoted)
    fake = _receiving(_bot("unrestricted", chat_limit=10))
    fake.get_cog("ChannelManager").record_bot_reply = lambda *a: None
    message = _Message(_Channel(), mention=False)
    message.reference = SimpleNamespace(
        type=getattr(discord.MessageReferenceType, kind), resolved=None, cached_message=_Quoted(),
    )
    await PigPig.on_message(fake, message)
    assert len(fake.handled) == answers


async def test_no_relevance_check_where_the_bot_may_not_speak():
    fake = _receiving(_bot("unrestricted"))
    channels = fake.get_cog("ChannelManager")
    channels.is_allowed_channel = lambda channel, guild_id: (False, True, "unrestricted")

    async def should_auto_respond(message, guild_id):
        raise AssertionError("judged")

    reported = []
    channels.should_auto_respond = should_auto_respond

    async def report(error, *args):
        reported.append(error)

    original, bot_module.func.report_error = bot_module.func.report_error, report
    try:
        await PigPig.on_message(fake, _Message(_Channel(), mention=False))
    finally:
        bot_module.func.report_error = original
    assert reported == [] and fake.handled == []


async def test_sigterm_closes_like_ctrl_c() -> None:
    """SIGTERM cancels the main task even with the integrated dashboard running."""
    script = textwrap.dedent("""
        import asyncio, os, signal
        from types import SimpleNamespace
        from bot import handle_sigterm_like_ctrl_c
        from dashboard import main as dashboard_main
        from dashboard.auth import token_store

        async def nothing():
            return None

        class App:
            state = SimpleNamespace(stats_collector=SimpleNamespace(initialize=nothing))
            async def __call__(self, scope, receive, send):
                raise RuntimeError("No lifespan")

        async def main():
            handle_sigterm_like_ctrl_c()
            dashboard_main.base_config = SimpleNamespace(dashboard={"host": "127.0.0.1", "port": 0})
            dashboard_main.create_app = lambda bot: App()
            token_store.initialize = nothing
            bot = SimpleNamespace()
            await dashboard_main.start_dashboard(bot)
            try:
                for _ in range(100):
                    if bot._dashboard_server.started:
                        break
                    await asyncio.sleep(0.05)
                assert bot._dashboard_server.started
                os.kill(os.getpid(), signal.SIGTERM)
                await asyncio.sleep(5)
            finally:
                await asyncio.sleep(0)
                print("closed cleanly", flush=True)

        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            print("stopped", flush=True)
    """)
    done = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert "closed cleanly" in done.stdout and "stopped" in done.stdout, done.stderr[-2000:]


async def test_a_used_dashboard_port_does_not_end_the_bot(monkeypatch):
    from dashboard import main as dashboard_main

    async def nothing():
        return None

    class _App:
        state = SimpleNamespace(stats_collector=SimpleNamespace(initialize=nothing))

        async def __call__(self, scope, receive, send):
            raise RuntimeError("no lifespan")

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        config = SimpleNamespace(dashboard={"host": "127.0.0.1", "port": taken.getsockname()[1]})
        monkeypatch.setattr(dashboard_main, "base_config", config)
        monkeypatch.setattr(dashboard_main, "create_app", lambda bot: _App())
        from dashboard.auth import token_store
        monkeypatch.setattr(token_store, "initialize", nothing)
        handler = signal.getsignal(signal.SIGTERM)
        bot = SimpleNamespace()
        await dashboard_main.start_dashboard(bot)
        await asyncio.wait_for(bot._dashboard_task, 10)
        assert signal.getsignal(signal.SIGTERM) is handler
