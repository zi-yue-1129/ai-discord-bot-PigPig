"""Offline regressions for attachment ingestion, privacy, and bounded image work."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from addons.rate_limiter import LimitRule, RateLimiter
from cogs.memory.services import attachment_context as context
from cogs.memory.services.event_summarization_service import EventSummarizationService
from llm.tools import user_stats


def _channel(
    *, public: bool = True, nsfw: bool = False,
    channel_type: discord.ChannelType = discord.ChannelType.text,
    parent: Optional[SimpleNamespace] = None,
) -> SimpleNamespace:
    """Build a channel checked by the real Discord audience permission helper."""
    guild = SimpleNamespace(id=100, default_role=object())
    return SimpleNamespace(
        id=200, guild=guild, nsfw=nsfw, type=channel_type, parent=parent,
        overwrites={}, permissions_for=Mock(return_value=discord.Permissions(
            view_channel=public, read_message_history=True,
        )),
    )


def _attachment(
    attachment_id: int = 1, *, filename: str = "cat.png",
    content_type: str = "image/png", size: int = 3, data: bytes = b"cat",
) -> SimpleNamespace:
    """Build a Discord attachment whose download is observable without network access."""
    return SimpleNamespace(
        id=attachment_id, filename=filename, content_type=content_type,
        size=size, read=AsyncMock(return_value=data),
    )


def _message(
    message_id: int = 10, *, attachments: Optional[list[Any]] = None,
    channel: Optional[SimpleNamespace] = None, author_id: int = 42,
) -> SimpleNamespace:
    """Build a complete message for attachment and summarizer entry points."""
    channel = channel if channel is not None else _channel()
    return SimpleNamespace(
        id=message_id, guild=channel.guild, channel=channel,
        author=SimpleNamespace(id=author_id, display_name="Ada", name="ada"),
        content="Look at this", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        attachments=attachments if attachments is not None else [], stickers=[], embeds=[],
    )


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Isolate the caption cache and replace only external model and opt-out reads."""
    context._cache.clear()
    hidden: set[int] = set()

    def hidden_members(runtime: Any, guild_id: int) -> set[int]:
        """Return a snapshot so tests model opt-outs changing during awaited work."""
        return set(hidden)

    monkeypatch.setattr(user_stats, "hidden_member_ids", hidden_members)
    bot = SimpleNamespace(rate_limiter=RateLimiter({
        "memory_image": LimitRule(max_requests=100, per_seconds=3600),
    }))
    settings = SimpleNamespace(attachment_context_enabled=True, attachment_images_per_batch=5)
    model = AsyncMock(return_value="A cat on a keyboard")
    return SimpleNamespace(
        bot=bot, settings=settings, model=model, hidden=hidden,
        describer=context.AttachmentDescriber(bot, settings, describe_image=model),
    )


@pytest.mark.parametrize(("text", "limit", "expected"), [
    (" <hello>\n https://example.org/a www.example.org @everyone  world ", 100,
     "hello ＠everyone world"),
    ("abcdefgh", 4, "abcd"),
    (None, 20, ""),
    ("https://example.org/private", 5, ""),
])
def test_clean_strips_links_mentions_and_truncates(text: Any, limit: int, expected: str) -> None:
    """Keep attachment notes single-line, link-free, and within their text budget."""
    assert context.clean(text, limit) == expected


@pytest.mark.asyncio
async def test_text_notes_include_files_stickers_and_embed_titles(harness: SimpleNamespace) -> None:
    """Capture useful metadata without retaining URLs or downloading ordinary files."""
    attachment = _attachment(filename="notes.txt", content_type="text/plain")
    message = _message(attachments=[attachment])
    message.stickers = [SimpleNamespace(name="wave https://example.org/sticker")]
    message.embeds = [SimpleNamespace(title="A title https://example.org/secret")]

    assert await harness.describer.describe([message]) == {10: [
        "text attachment: notes.txt", "sticker: wave", "link preview: A title",
    ]}
    attachment.read.assert_not_awaited()
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", [None, {42}])
async def test_hidden_or_unreadable_optouts_produce_no_notes(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, hidden: Optional[set[int]],
) -> None:
    """Fail closed for every kind of attachment metadata, including model input."""
    def read_hidden(runtime: Any, guild_id: int) -> Optional[set[int]]:
        """Represent the production reader's unavailable and opted-out outcomes."""
        return hidden

    monkeypatch.setattr(user_stats, "hidden_member_ids", read_hidden)
    message = _message(attachments=[_attachment()])
    message.stickers = [SimpleNamespace(name="wave")]
    message.embeds = [SimpleNamespace(title="secret")]
    assert await harness.describer.describe([message]) == {}
    message.attachments[0].read.assert_not_awaited()
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "private", "nsfw", "parent_nsfw", "private_thread", "missing_parent", "dm",
])
async def test_restricted_channels_never_describe_images(harness: SimpleNamespace, kind: str) -> None:
    """Only a public, non-NSFW channel with known permissions may upload images."""
    channel = _channel(public=kind != "private", nsfw=kind == "nsfw")
    if kind in {"parent_nsfw", "private_thread", "missing_parent"}:
        channel.type = (discord.ChannelType.private_thread if kind == "private_thread"
                        else discord.ChannelType.public_thread)
        channel.parent = None if kind == "missing_parent" else _channel(nsfw=kind == "parent_nsfw")
    if kind == "dm":
        channel.guild = None
    attachment = _attachment()
    assert await harness.describer.describe([_message(channel=channel, attachments=[attachment])]) == {
        10: ["image attachment: cat.png"],
    }
    harness.model.assert_not_awaited()
    attachment.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_thread_can_describe_images(harness: SimpleNamespace) -> None:
    """A public thread inherits its public parent's permission checks."""
    channel = _channel(channel_type=discord.ChannelType.public_thread, parent=_channel())
    result = await harness.describer.describe([_message(channel=channel, attachments=[_attachment()])])
    assert result == {10: ["image (cat.png): A cat on a keyboard"]}
    harness.model.assert_awaited_once_with(b"cat", "image/png")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 4 * 1024 * 1024 + 1])
async def test_invalid_or_oversized_images_are_not_downloaded(harness: SimpleNamespace, size: int) -> None:
    """Reject unknown sizes and files above the four MiB upload limit."""
    attachment = _attachment(size=size)
    assert await harness.describer.describe([_message(attachments=[attachment])]) == {
        10: ["image attachment: cat.png"],
    }
    attachment.read.assert_not_awaited()
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_downloaded_bytes_are_checked_before_upload(harness: SimpleNamespace) -> None:
    """Do not trust a stale or inaccurate Discord size field."""
    attachment = _attachment(data=b"x" * (4 * 1024 * 1024 + 1))
    assert await harness.describer.describe([_message(attachments=[attachment])]) == {
        10: ["image attachment: cat.png"],
    }
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_exactly_four_mib_is_allowed(harness: SimpleNamespace) -> None:
    """The size boundary is inclusive for a supported image type."""
    attachment = _attachment(size=4 * 1024 * 1024)
    assert "A cat" in (await harness.describer.describe([_message(attachments=[attachment])]))[10][0]
    harness.model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_budget", [5, 50])
async def test_at_most_five_images_are_described_per_batch(
    harness: SimpleNamespace, configured_budget: int,
) -> None:
    """Enforce the hard cap across messages even when configuration requests more."""
    harness.settings.attachment_images_per_batch = configured_budget
    messages = [_message(index + 10, attachments=[_attachment(index + 1)]) for index in range(7)]
    result = await harness.describer.describe(messages)
    assert harness.model.await_count == 5
    assert result[14] == ["image (cat.png): A cat on a keyboard"]
    assert result[15] == ["image attachment: cat.png"]
    assert result[16] == ["image attachment: cat.png"]


@pytest.mark.asyncio
async def test_rate_limit_wait_skips_download_and_description(harness: SimpleNamespace) -> None:
    """A throttled batch still contributes filename metadata immediately."""
    harness.bot.rate_limiter = SimpleNamespace(take=Mock(return_value=(12.0, None)))
    attachment = _attachment()
    assert await harness.describer.describe([_message(attachments=[attachment])]) == {
        10: ["image attachment: cat.png"],
    }
    harness.bot.rate_limiter.take.assert_called_once_with("memory_image", 100)
    attachment.read.assert_not_awaited()
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_limiter_fails_closed_for_images(harness: SimpleNamespace) -> None:
    """A missing usage guard cannot silently allow unlimited model calls."""
    harness.bot.rate_limiter = None
    result = await harness.describer.describe([_message(attachments=[_attachment()])])
    assert result == {10: ["image attachment: cat.png"]}
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_limiter_failure_preserves_plain_text(harness: SimpleNamespace) -> None:
    """An image quota outage must not discard the metadata-only fallback."""
    harness.bot.rate_limiter = SimpleNamespace(take=Mock(side_effect=RuntimeError("quota unavailable")))
    assert await harness.describer.describe([_message(attachments=[_attachment()])]) == {
        10: ["image attachment: cat.png"],
    }
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_failure_preserves_plain_text(harness: SimpleNamespace) -> None:
    """A failed caption is optional; filenames, stickers, and previews survive."""
    harness.model.side_effect = RuntimeError("model unavailable")
    message = _message(attachments=[_attachment()])
    message.stickers = [SimpleNamespace(name="wave")]
    assert await harness.describer.describe([message]) == {
        10: ["image attachment: cat.png", "sticker: wave"],
    }


@pytest.mark.asyncio
async def test_cache_prevents_repeated_downloads_and_model_calls(harness: SimpleNamespace) -> None:
    """A repeated summarization uses the successful caption without spending quota."""
    attachment = _attachment()
    message = _message(attachments=[attachment])
    expected = {10: ["image (cat.png): A cat on a keyboard"]}
    assert await harness.describer.describe([message]) == expected
    assert await context.AttachmentDescriber(
        harness.bot, harness.settings, describe_image=harness.model,
    ).describe([message]) == expected
    attachment.read.assert_awaited_once()
    harness.model.assert_awaited_once()


@pytest.mark.asyncio
async def test_cache_does_not_bypass_current_privacy(harness: SimpleNamespace) -> None:
    """Cached descriptions cannot outlive an author's opt-out or channel restriction."""
    message = _message(attachments=[_attachment()])
    await harness.describer.describe([message])
    message.channel.nsfw = True
    assert await harness.describer.describe([message]) == {10: ["image attachment: cat.png"]}
    harness.hidden.add(42)
    assert await harness.describer.describe([message]) == {}
    harness.model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["optout", "private", "nsfw"])
async def test_privacy_is_rechecked_after_download(harness: SimpleNamespace, change: str) -> None:
    """A privacy change while downloading must prevent the subsequent model upload."""
    message = _message(attachments=[_attachment()])

    async def download() -> bytes:
        """Change visibility at the download's scheduling boundary."""
        if change == "optout":
            harness.hidden.add(42)
        elif change == "nsfw":
            message.channel.nsfw = True
        else:
            message.channel.permissions_for.return_value.view_channel = False
        return b"cat"

    message.attachments[0].read.side_effect = download
    expected = {} if change == "optout" else {10: ["image attachment: cat.png"]}
    assert await harness.describer.describe([message]) == expected
    harness.model.assert_not_awaited()


@pytest.mark.asyncio
async def test_optout_during_model_call_discards_notes_and_cache(harness: SimpleNamespace) -> None:
    """Do not retain captions or filename notes when the author opts out in flight."""
    async def caption(data: bytes, mime: str) -> str:
        """Represent an opt-out arriving while the external model is running."""
        harness.hidden.add(42)
        return "private cat"

    harness.model.side_effect = caption
    assert await harness.describer.describe([_message(attachments=[_attachment()])]) == {}
    assert not context._cache


@pytest.mark.asyncio
async def test_later_await_revalidates_earlier_message_notes(harness: SimpleNamespace) -> None:
    """A batch must not retain an earlier author's notes after a later image yields."""
    async def caption(data: bytes, mime: str) -> str:
        """Opt out the first message's author during the second one's caption."""
        harness.hidden.add(42)
        return "a cat"

    harness.model.side_effect = caption
    first = _message(attachments=[_attachment(content_type="text/plain", filename="secret.txt")])
    second = _message(11, author_id=43, attachments=[_attachment(2)])
    assert await harness.describer.describe([first, second]) == {11: ["image (cat.png): a cat"]}


@pytest.mark.asyncio
async def test_concurrent_batches_share_one_caption(harness: SimpleNamespace) -> None:
    """Concurrent summarizers must not double-spend quota on the same attachment."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def caption(data: bytes, mime: str) -> str:
        """Hold the model response until another batch has had a chance to join."""
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=2)
        return "a cat"

    harness.model.side_effect = caption
    message = _message(attachments=[_attachment()])
    first = asyncio.create_task(harness.describer.describe([message]))
    second: Optional[asyncio.Task[dict[int, list[str]]]] = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = asyncio.create_task(context.AttachmentDescriber(
            harness.bot, harness.settings, describe_image=harness.model,
        ).describe([message]))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=3)
        assert results == [{10: ["image (cat.png): a cat"]}] * 2
        harness.model.assert_awaited_once()
        message.attachments[0].read.assert_awaited_once()
    finally:
        release.set()
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_equal_filenames_keep_their_own_captions(harness: SimpleNamespace) -> None:
    """Two files with equal names can show different images and must keep distinct notes."""
    harness.model.side_effect = ["a cat", "a dog"]
    message = _message(attachments=[_attachment(1), _attachment(2, data=b"dog")])
    assert await harness.describer.describe([message]) == {
        10: ["image (cat.png): a cat", "image (cat.png): a dog"],
    }


@pytest.mark.asyncio
async def test_shared_caption_timeout_preserves_metadata(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A follower must keep filenames if the owner is delayed by a privacy read."""
    blocked = threading.Event()
    release = threading.Event()
    reads = 0
    lock = threading.Lock()

    def read_hidden(runtime: Any, guild_id: int) -> set[int]:
        """Hold the owner's post-download read beyond the follower's wait budget."""
        nonlocal reads
        with lock:
            reads += 1
            read_number = reads
        if read_number == 2:
            blocked.set()
            if not release.wait(timeout=2):
                raise TimeoutError("privacy test gate was not released")
        return set()

    monkeypatch.setattr(user_stats, "hidden_member_ids", read_hidden)
    monkeypatch.setattr(context, "IMAGE_READ_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(context, "IMAGE_DESCRIPTION_TIMEOUT_SECONDS", 0.01)
    message = _message(attachments=[_attachment()])
    owner = asyncio.create_task(harness.describer.describe([message]))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(blocked.wait, 1), timeout=1.5)
        result = await asyncio.wait_for(harness.describer.describe([message]), timeout=1)
        assert result == {10: ["image attachment: cat.png"]}
    finally:
        release.set()
        await asyncio.wait_for(owner, timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_owner", [True, False])
async def test_shared_caption_cancellation_releases_waiters_and_allows_retry(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, cancel_owner: bool,
) -> None:
    """Owner cancellation resolves followers; follower cancellation leaves the owner intact."""
    arrivals: asyncio.Queue[None] = asyncio.Queue()
    started = asyncio.Event()
    release = asyncio.Event()
    original_caption = harness.describer._caption

    async def observe_caption(attachment: Any, message: Any) -> tuple[Optional[str], bool]:
        """Signal arrival before entering the real caption owner/follower implementation."""
        arrivals.put_nowait(None)
        return await original_caption(attachment, message)

    async def caption(data: bytes, mime: str) -> str:
        """Hold the real caption boundary until cancellation ownership is exercised."""
        started.set()
        await asyncio.wait_for(release.wait(), timeout=3)
        return "a cat"

    monkeypatch.setattr(harness.describer, "_caption", observe_caption)
    harness.model.side_effect = caption
    message = _message(attachments=[_attachment()])
    tasks: list[asyncio.Task[dict[int, list[str]]]] = []
    try:
        tasks.append(asyncio.create_task(harness.describer.describe([message])))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(arrivals.get(), timeout=1)
        for _ in range(2):
            tasks.append(asyncio.create_task(harness.describer.describe([message])))
            await asyncio.wait_for(arrivals.get(), timeout=1)
        cancelled_index = 0 if cancel_owner else 1
        tasks[cancelled_index].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[cancelled_index], timeout=1)
        release.set()
        survivors = [task for index, task in enumerate(tasks) if index != cancelled_index]
        results = await asyncio.wait_for(asyncio.gather(*survivors), timeout=2)
        expected = ("image attachment: cat.png" if cancel_owner else "image (cat.png): a cat")
        assert results == [{10: [expected]}] * 2
        assert not context._pending
        assert await harness.describer.describe([message]) == {10: ["image (cat.png): a cat"]}
        assert harness.model.await_count == (2 if cancel_owner else 1)
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["download", "model"])
async def test_hung_optional_work_has_a_timeout(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    """A stuck download or caption cannot stall memory ingestion indefinitely."""
    async def hang(*args: Any) -> str:
        """Simulate an external operation that never completes on its own."""
        await asyncio.Event().wait()
        return "unreachable"

    monkeypatch.setattr(context, "IMAGE_READ_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(context, "IMAGE_DESCRIPTION_TIMEOUT_SECONDS", 0.01, raising=False)
    attachment = _attachment()
    if stage == "download":
        attachment.read.side_effect = hang
    else:
        harness.model.side_effect = hang
    result = await asyncio.wait_for(
        harness.describer.describe([_message(attachments=[attachment])]), timeout=0.5,
    )
    assert result == {10: ["image attachment: cat.png"]}


@pytest.mark.asyncio
async def test_attachment_notes_fit_discord_length_with_emoji(harness: SimpleNamespace) -> None:
    """Count UTF-16 units so six maximum-size notes remain safe for Discord text."""
    harness.model.return_value = "🐈" * 120
    attachments = [_attachment(index + 1, filename="🐈" * 60) for index in range(6)]
    result = await harness.describer.describe([_message(attachments=attachments)])
    assert len(result[10]) <= 6
    assert len("\n".join(result[10]).encode("utf-16-le")) // 2 <= 2000


@pytest.mark.asyncio
async def test_untrusted_mime_type_cannot_inject_unbounded_notes(harness: SimpleNamespace) -> None:
    """Filename sanitization must also apply to attachment type labels."""
    attachment = _attachment(content_type="@everyone " + "x" * 3000 + "/unknown")
    result = await harness.describer.describe([_message(attachments=[attachment])])
    note = result[10][0]
    assert "@" not in note
    assert len(note) <= 200


@pytest.mark.asyncio
async def test_channel_restriction_during_caption_discards_description(harness: SimpleNamespace) -> None:
    """An image response cannot be retained after the channel becomes NSFW."""
    message = _message(attachments=[_attachment()])

    async def caption(data: bytes, mime: str) -> str:
        """Simulate a moderation change while the model responds."""
        message.channel.nsfw = True
        return "restricted cat"

    harness.model.side_effect = caption
    assert await harness.describer.describe([message]) == {10: ["image attachment: cat.png"]}
    assert not context._cache


@pytest.mark.asyncio
async def test_real_server_quota_is_shared_across_authors(harness: SimpleNamespace) -> None:
    """The memory image allowance belongs to the guild, rather than each author."""
    harness.bot.rate_limiter = RateLimiter({
        "memory_image": LimitRule(max_requests=1, per_seconds=3600),
    })
    messages = [
        _message(10, attachments=[_attachment(1)]),
        _message(11, author_id=43, attachments=[_attachment(2)]),
    ]
    assert await harness.describer.describe(messages) == {
        10: ["image (cat.png): A cat on a keyboard"], 11: ["image attachment: cat.png"],
    }
    harness.model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["download", "oversized", "optout"])
async def test_unused_image_reservation_is_refunded(harness: SimpleNamespace, failure: str) -> None:
    """Pre-upload failures cannot exhaust the guild's model allowance."""
    harness.bot.rate_limiter = RateLimiter({
        "memory_image": LimitRule(max_requests=1, per_seconds=3600),
    })
    attachment = _attachment()

    async def download() -> bytes:
        """Fail or revoke consent before the first image reaches a model."""
        if failure == "download":
            raise OSError("download unavailable")
        if failure == "optout":
            harness.hidden.add(42)
            return b"cat"
        return b"x" * (4 * 1024 * 1024 + 1)

    attachment.read.side_effect = download
    first = _message(attachments=[attachment])
    second = _message(11, author_id=43, attachments=[_attachment(2)])
    result = await harness.describer.describe([first, second])
    assert result[11] == ["image (cat.png): A cat on a keyboard"]
    harness.model.assert_awaited_once_with(b"cat", "image/png")


@pytest.mark.asyncio
async def test_optout_reads_run_off_event_loop(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked SQLite opt-out read must not block Discord's event loop."""
    reader_threads: list[int] = []

    def read_hidden(runtime: Any, guild_id: int) -> set[int]:
        """Record the executing thread for the synchronous database boundary."""
        reader_threads.append(threading.get_ident())
        return set()

    monkeypatch.setattr(user_stats, "hidden_member_ids", read_hidden)
    assert await harness.describer.describe([_message(attachments=[_attachment()])])
    assert reader_threads
    assert threading.get_ident() not in reader_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("has_attachment", [True, False])
async def test_process_message_group_attaches_notes_only_when_present(
    harness: SimpleNamespace, has_attachment: bool,
) -> None:
    """Exercise real message preparation and note extraction before the LLM boundary."""
    message = _message(attachments=[_attachment(filename="notes.txt", content_type="text/plain")]
                       if has_attachment else [])
    summary = AsyncMock(return_value=SimpleNamespace(fragments=[]))
    service = object.__new__(EventSummarizationService)
    service.bot = harness.bot
    service.settings = harness.settings
    service._get_llm_summary = summary

    assert await service._process_message_group([message], "previous context") == []
    expected: dict[str, Any] = {"id": 1, "author": "Ada", "content": "Look at this"}
    if has_attachment:
        expected["attachments"] = ["text attachment: notes.txt"]
    summary.assert_awaited_once_with([expected], "previous context", guild_id="100")
