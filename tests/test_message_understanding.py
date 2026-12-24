"""Replies, text files, stickers, forwards, the message menus and /missed."""

from __future__ import annotations

import asyncio
import base64
import datetime
import io
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import discord
import pytest
from discord import app_commands
from PIL import Image

from addons.command_translator import CommandTranslator
from addons.rate_limiter import LimitRule, RateLimiter
from cogs import message_menus, summarizer
from cogs.message_menus import MessageMenus, quote_for_reminder
from cogs.summarizer import SummarizerCog
from llm.memory.short_term import ShortTermMemoryProvider
from llm.utils import attachment_processor
from llm.utils.message_content import fetch_replied_message, readable_text

BOT_ID = 999
NOW = datetime.datetime(2026, 5, 5, 14, 6, 8, tzinfo=datetime.timezone.utc)


def _msg(message_id: int, text: str = "", *, author: int = 42, channel: Any = None, **extra: Any) -> SimpleNamespace:
    fields: Dict[str, Any] = dict(
        id=message_id, content=text, attachments=[], stickers=[], message_snapshots=[], embeds=[],
        reactions=[], reference=None, created_at=NOW, channel=channel, jump_url=f"https://discord.com/{message_id}",
        author=SimpleNamespace(name=f"u{author}", display_name=f"u{author}", id=author, bot=False),
    )
    fields.update(extra)
    return SimpleNamespace(**fields)


def _file(file_id: int, name: str, content_type: Optional[str] = None) -> SimpleNamespace:
    return SimpleNamespace(id=file_id, filename=name, content_type=content_type, url=f"u{file_id}", size=10)


class _Channel:
    id = 5
    name = "general"

    def __init__(self, newest_first: List[Any], extra: Optional[Dict[int, Any]] = None) -> None:
        self.messages = newest_first
        self.extra = extra or {}
        self.fetched: List[int] = []

    def history(self, limit: int, **kwargs: Any) -> Any:
        async def generator() -> Any:
            for message in self.messages[:limit]:
                yield message

        return generator()

    async def fetch_message(self, message_id: int) -> Any:
        self.fetched.append(message_id)
        if message_id not in self.extra:
            raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        return self.extra[message_id]


def _downloads(monkeypatch: pytest.MonkeyPatch, files: Dict[str, bytes]) -> None:
    async def download(url: str) -> bytes:
        return files[url]

    monkeypatch.setattr(attachment_processor, "_download", download)


def _history_text(channel: _Channel, answered: Any) -> List[str]:
    bot = SimpleNamespace(user=SimpleNamespace(id=BOT_ID))
    provider = ShortTermMemoryProvider(bot=bot, limit=10)
    rendered = asyncio.run(provider.get(answered))
    return ["\n".join(p["text"] for p in m.content if p["type"] == "text") for m in rendered]


def test_an_old_replied_to_message_is_given_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    long_text = "開頭" + "字" * 100 + "結尾"
    old = _msg(1, long_text, author=7, attachments=[_file(11, "notes.txt", "text/plain")])
    reply = _msg(50, "這是什麼", reference=SimpleNamespace(message_id=1, channel_id=5, type=None))
    channel = _Channel([reply], {1: old})
    reply.channel = channel
    _downloads(monkeypatch, {"u11": b"hello from the old file"})

    text = _history_text(channel, reply)[-1]

    assert long_text in text and "hello from the old file" in text
    assert "older than the history above" in text and channel.fetched == [1]


def test_a_reply_to_a_message_in_the_history_is_not_repeated() -> None:
    old = _msg(1, "原本的話")
    reply = _msg(2, "這個", reference=SimpleNamespace(message_id=1, channel_id=5, type=None, resolved=None, cached_message=old))
    channel = _Channel([reply, old])
    reply.channel = old.channel = channel

    text = _history_text(channel, reply)[-1]

    assert "older than the history above" not in text and channel.fetched == []


@pytest.mark.asyncio
async def test_a_reply_is_not_followed_into_another_channel_or_when_deleted() -> None:
    channel = _Channel([])
    elsewhere = _msg(2, channel=channel, reference=SimpleNamespace(message_id=1, channel_id=6, type=None))
    deleted = _msg(3, channel=channel, reference=SimpleNamespace(message_id=1, channel_id=5, type=None))

    assert await fetch_replied_message(elsewhere) is None and channel.fetched == []
    assert await fetch_replied_message(deleted) is None


def test_forwards_stickers_and_files_are_not_blank() -> None:
    snapshot = SimpleNamespace(content="轉來的內容 <eom>", attachments=[_file(1, "a.log")], stickers=[], embeds=[])
    message = _msg(1, stickers=[SimpleNamespace(id=3, name="wave")], message_snapshots=[snapshot])

    text = readable_text(message)

    assert "[Forwarded message] 轉來的內容" in text and "<eom>" not in text
    assert "[Sticker: wave]" in text and "[File: a.log]" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("name, content_type", [
    ("message.txt", "text/plain; charset=utf-8"), ("main.py", None), ("app.ts", "video/mp2t"),
    ("data.json", "application/json"),
])
async def test_text_and_code_files_are_read(monkeypatch: pytest.MonkeyPatch, name: str, content_type: Any) -> None:
    _downloads(monkeypatch, {"u1": "內容 <som>".encode("cp950")})

    parts = await attachment_processor.process_attachment(_file(1, name, content_type))

    assert "內容" in parts[0]["text"] and "<som>" not in parts[0]["text"]
    assert parts[0]["text"].startswith(attachment_processor.TEXT_FILE_PREFIX)


@pytest.mark.asyncio
async def test_a_long_text_file_keeps_both_ends_and_a_binary_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _downloads(monkeypatch, {"u1": b"START" + b"x" * 50000 + b"END", "u2": b"\x00\x01\x02"})

    long_part = (await attachment_processor.process_attachment(_file(1, "a.log")))[0]["text"]
    binary = (await attachment_processor.process_attachment(_file(2, "b.txt")))[0]["text"]

    assert "START" in long_part and "END" in long_part and len(long_part) < 7000
    assert "not a text file" in binary


def test_files_across_the_history_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [_msg(i, attachments=[_file(i, f"{i}.txt")]) for i in range(5, 0, -1)]
    channel = _Channel(messages)
    for message in messages:
        message.channel = channel
    _downloads(monkeypatch, {f"u{i}": str(i).encode() * 20000 for i in range(1, 6)})

    texts = _history_text(channel, messages[0])

    assert sum(len(t) for t in texts) < 15000
    assert len(texts[-1]) > 5000, "the newest file is kept whole"
    assert "Contents left out" in texts[0]


# ------------------------------------------------------------------ /missed and menus


class _Interaction:
    def __init__(self, channel: Any, user: int = 42, can_read: bool = True) -> None:
        self.guild_id = 1
        self.channel = channel
        self.user = SimpleNamespace(id=user)
        self.locale = discord.Locale.taiwan_chinese
        self.permissions = SimpleNamespace(read_message_history=can_read)
        self.sent: List[Dict[str, Any]] = []

        async def send(content: Any = None, **kwargs: Any) -> None:
            self.sent.append({"content": content, **kwargs})

        async def nothing(**kwargs: Any) -> None:
            return None

        self.response = SimpleNamespace(defer=nothing, send_message=send)
        self.followup = SimpleNamespace(send=send)
        self.edit_original_response = nothing


def _bot(hidden: Any = frozenset()) -> SimpleNamespace:
    leaderboard = SimpleNamespace(store=SimpleNamespace(read_optouts=lambda guild_id: set(hidden)))
    return SimpleNamespace(
        get_cog=lambda name: leaderboard if name == "LeaderboardCog" else None,
        rate_limiter=RateLimiter({"chat": LimitRule(2, 60)}),
    )


def _cog(bot: Any) -> SummarizerCog:
    cog = SummarizerCog.__new__(SummarizerCog)
    cog.bot, cog.lang_manager, cog.MAX_CHAR_COUNT, cog.EMBED_DESC_LIMIT = bot, None, 15000, 4000
    return cog


def _model(monkeypatch: pytest.MonkeyPatch, module: Any, answer: str = "a summary") -> List[Any]:
    given: List[Any] = []

    class _Agent:
        async def ainvoke(self, state: Any) -> Any:
            given.extend(state["messages"])
            return {"messages": [SimpleNamespace(content=answer)]}

    monkeypatch.setattr(module, "ModelManager", lambda: SimpleNamespace(get_model=lambda *a, **k: ("m", None)))
    monkeypatch.setattr(module, "create_model_instance", lambda *a, **k: object())
    monkeypatch.setattr(module, "create_agent", lambda **k: _Agent())
    return given


@pytest.mark.asyncio
async def test_missed_starts_after_the_askers_last_message_and_is_private(monkeypatch: pytest.MonkeyPatch) -> None:
    given = _model(monkeypatch, summarizer, "s" * 9000)
    channel = _Channel([_msg(4, "new two", author=2), _msg(3, "new one", author=3), _msg(2, "mine", author=42),
                        _msg(1, "already seen", author=2)])
    interaction = _Interaction(channel)

    await SummarizerCog.missed.callback(_cog(_bot()), interaction)

    said = " ".join(str(m.content) for m in given)
    assert "new one" in said and "new two" in said and "already seen" not in said and "mine" not in said
    assert len(interaction.sent) > 1 and all(s["ephemeral"] for s in interaction.sent)


@pytest.mark.asyncio
async def test_missed_with_nothing_new_costs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    given = _model(monkeypatch, summarizer)
    bot = _bot()
    interaction = _Interaction(_Channel([_msg(1, "mine", author=42)]))

    await SummarizerCog.missed.callback(_cog(bot), interaction)

    assert not given and "haven't missed" in interaction.sent[0]["content"]
    assert bot.rate_limiter.hit("chat", 42) == 0 and bot.rate_limiter.hit("chat", 42) == 0


@pytest.mark.asyncio
async def test_no_summary_without_read_history(monkeypatch: pytest.MonkeyPatch) -> None:
    given = _model(monkeypatch, summarizer)
    interaction = _Interaction(_Channel([_msg(1, "secret")]), can_read=False)

    await SummarizerCog.missed.callback(_cog(_bot()), interaction)
    await _cog(_bot()).summarize_from(interaction, _msg(1))

    assert not given and len(interaction.sent) == 2


@pytest.mark.asyncio
async def test_summarize_from_skips_hidden_members(monkeypatch: pytest.MonkeyPatch) -> None:
    given = _model(monkeypatch, summarizer)
    interaction = _Interaction(_Channel([_msg(3, "hidden words", author=11), _msg(2, "open words", author=2)]))

    await _cog(_bot(hidden={11})).summarize_from(interaction, _msg(2))

    said = " ".join(str(m.content) for m in given)
    assert "open words" in said and "hidden words" not in said


@pytest.mark.asyncio
async def test_explaining_answers_only_the_asker_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    given = _model(monkeypatch, message_menus, "<think>x</think>意思是你好")
    bot = _bot()
    cog = MessageMenus(bot)
    interaction = _Interaction(_Channel([]))

    await cog.explain_menu(interaction, _msg(1, "bonjour"))

    assert "bonjour" in str(given[0].content)
    assert interaction.sent[0]["content"] == "意思是你好" and interaction.sent[0]["ephemeral"]
    bot.rate_limiter.hit("chat", 42)
    await cog.explain_menu(interaction, _msg(1, "bonjour"))
    assert len(given) == 1, "over the quota, the model is not called"


@pytest.mark.asyncio
async def test_a_reminder_from_a_menu_links_the_message_and_hides_hidden_members() -> None:
    stored: List[Dict[str, Any]] = []

    async def set_logic(**kwargs: Any) -> str:
        stored.append(kwargs)
        return "ok"

    bot = _bot(hidden={11})
    others = bot.get_cog
    bot.get_cog = lambda name: SimpleNamespace(_set_reminder_logic=set_logic) if name == "ReminderCog" else others(name)
    cog = MessageMenus(bot)
    interaction = _Interaction(_Channel([]))

    await cog.set_reminder(interaction, _msg(1, "@everyone meet http://x.io", author=2), "10分鐘後", "", "1")
    await cog.set_reminder(interaction, _msg(2, "private words", author=11), "10分鐘後", "", "1")

    assert "@everyone" not in stored[0]["message"] and "x.io" not in stored[0]["message"]
    assert stored[0]["message"].endswith("https://discord.com/1")
    assert stored[1]["message"] == "https://discord.com/2"
    assert stored[0]["target_user"] is interaction.user


def test_reminder_quotes_are_short_and_cannot_ping() -> None:
    quoted = quote_for_reminder("<@123> @here " + "a" * 500)

    assert "<@" not in quoted and "@here" not in quoted and len(quoted) <= 101


@pytest.mark.asyncio
async def test_menu_names_are_translated() -> None:
    translator = CommandTranslator("translations")
    menu = MessageMenus(_bot()).menus[0]
    context = app_commands.TranslationContext(
        location=app_commands.TranslationContextLocation.command_name, data=menu
    )

    text = await translator.translate(app_commands.locale_str("Remind me"), discord.Locale.taiwan_chinese, context)

    assert text == "提醒我"


@pytest.mark.asyncio
async def test_the_menus_register_and_unregister() -> None:
    from discord.ext import commands

    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    await bot.add_cog(MessageMenus(bot))
    names = [c.name for c in bot.tree.get_commands(type=discord.AppCommandType.message)]
    await bot.remove_cog("MessageMenus")

    assert names == ["Remind me", "Translate or explain", "Summarize from here"]
    assert not bot.tree.get_commands(type=discord.AppCommandType.message)


@pytest.mark.asyncio
async def test_a_picture_sticker_is_shown_on_white_and_a_vector_one_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(buffer, format="PNG")
    _downloads(monkeypatch, {"s": buffer.getvalue()})

    picture = await attachment_processor.process_sticker(
        SimpleNamespace(name="wave", format=discord.StickerFormatType.png, url="s")
    )
    vector = await attachment_processor.process_sticker(
        SimpleNamespace(name="spin", format=discord.StickerFormatType.lottie, url="s")
    )

    url = picture[1]["image_url"]["url"]
    pixel = Image.open(io.BytesIO(base64.b64decode(url.split("base64,")[1]))).getpixel((0, 0))
    assert min(pixel) > 240
    assert vector == [{"type": "text", "text": "[Sticker: spin]"}]
