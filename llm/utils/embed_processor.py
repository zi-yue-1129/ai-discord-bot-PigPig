# llm/utils/embed_processor.py
from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from addons.logging import get_logger
from addons.settings import attachment_config
from llm.utils.attachment_processor import picture_part, strip_turn_markers
from llm.utils.safe_media import fetch_public

if TYPE_CHECKING:
    import discord

log = get_logger(source=__name__, server_id="system")

_PICTURE_MAX_BYTES = 8 * 1024 * 1024
_PICTURE_TIMEOUT_SECONDS = 5.0
# All embed pictures of one history together; what is not there by then is left out.
_PICTURES_TIMEOUT_SECONDS = 8.0
_PICTURES_AT_ONCE = 4

# Loaded pictures by address. A failed one is kept as None for a while, or a dead picture in the
# history would slow down every reply in that channel.
_PICTURE_CACHE_SIZE = 64
_FAILURE_SECONDS = 600.0
_picture_cache: "OrderedDict[str, tuple[float, dict | None]]" = OrderedDict()

_YOUTUBE_MAXRES = re.compile(r"^(https://img\.youtube\.com/vi/[\w-]+/)maxresdefault\.jpg$")


def _usable_image_url(url: str) -> str:
    """Replaces YouTube's ``maxresdefault.jpg`` thumbnail, which 404s for some videos.

    Earlier music embeds in the channel history still use that URL, and a 404 while the
    model server fetches it fails the whole model call.

    Args:
        url: The image URL of an embed.

    Returns:
        The same URL, or the always-available ``hqdefault.jpg`` for YouTube thumbnails.
    """
    return _YOUTUBE_MAXRES.sub(r"\1hqdefault.jpg", url)


def _picture_url(picture: Any) -> str:
    """The address to load an embed picture from: Discord's own copy when there is one."""
    usable = _usable_image_url(picture.url)
    proxied = getattr(picture, "proxy_url", None)
    # A corrected address has no copy at Discord.
    return proxied if usable == picture.url and isinstance(proxied, str) and proxied else usable


def process_embed(embed: "discord.Embed") -> list[dict]:
    """Convert a Discord Embed to LangChain content_parts.

    Text fields (title, description, fields, url) are serialized as a single
    structured text part. Images and thumbnails are appended as image_url parts
    when ``attachment_config.embeds.include_images`` is enabled. Empty embeds
    (no text and no images) return an empty list.

    The image parts hold addresses that members choose, and some model clients download those
    themselves without any limit. Use :func:`load_embeds` for parts that go to a model.

    Args:
        embed: A Discord ``Embed`` object (or compatible mock) to convert.

    Returns:
        A list of content-part dicts compatible with the LangChain
        ``content_parts`` format. Each dict has at minimum a ``"type"`` key
        with value ``"text"`` or ``"image_url"``.
    """
    if not attachment_config.embeds.enabled:
        return []

    lines: list[str] = []

    if embed.title:
        lines.append(f"[Embed: {embed.title}]")
    if embed.description:
        lines.append(embed.description)
    if embed.fields:
        lines.append("Fields:")
        for field in embed.fields:
            lines.append(f"  • {field.name}: {field.value}")
    if embed.url:
        lines.append(f"URL: {embed.url}")

    parts: list[dict] = []

    if lines:
        parts.append({"type": "text", "text": strip_turn_markers("\n".join(lines))})

    if attachment_config.embeds.include_images:
        if embed.image and embed.image.url:
            parts.append({"type": "image_url", "image_url": {"url": _picture_url(embed.image)}})
        if embed.thumbnail and embed.thumbnail.url:
            parts.append({"type": "image_url", "image_url": {"url": _picture_url(embed.thumbnail)}})

    return parts


async def _load_picture(url: str, slots: asyncio.Semaphore) -> dict | None:
    """The picture at *url* as an inline content part, or None when it cannot be loaded."""
    cached = _picture_cache.get(url)
    if cached is not None and (cached[1] is not None or time.monotonic() < cached[0]):
        _picture_cache.move_to_end(url)
        return cached[1]
    try:
        async with slots:
            data = await fetch_public(url, max_bytes=_PICTURE_MAX_BYTES, timeout=_PICTURE_TIMEOUT_SECONDS)
        part = await picture_part(data)
    except Exception as e:
        log.warning(f"Embed picture left out ({type(e).__name__}): {url}")
        part = None
    _picture_cache[url] = (time.monotonic() + _FAILURE_SECONDS, part)
    _picture_cache.move_to_end(url)
    while len(_picture_cache) > _PICTURE_CACHE_SIZE:
        _picture_cache.popitem(last=False)
    return part


async def load_embeds(embeds: list) -> list[list[dict]]:
    """:func:`process_embed` for several embeds, with their pictures downloaded and inlined.

    Pictures that cannot be loaded in time are left out. The last embeds are loaded first, as
    they belong to the newest messages.

    Args:
        embeds: Discord embeds, oldest first.

    Returns:
        The content parts of each embed, in the same order.
    """
    processed = [process_embed(embed) for embed in embeds]
    urls = list(dict.fromkeys(
        part["image_url"]["url"]
        for parts in reversed(processed) for part in parts if part["type"] == "image_url"
    ))
    pictures: dict[str, dict | None] = {}
    if urls:
        slots = asyncio.Semaphore(_PICTURES_AT_ONCE)
        tasks = {url: asyncio.create_task(_load_picture(url, slots)) for url in urls}
        try:
            await asyncio.wait(tasks.values(), timeout=_PICTURES_TIMEOUT_SECONDS)
        finally:
            for task in tasks.values():
                task.cancel()
        pictures = {
            url: task.result() for url, task in tasks.items()
            if task.done() and not task.cancelled() and task.exception() is None
        }
    result = []
    for parts in processed:
        loaded = [part if part["type"] != "image_url" else pictures.get(part["image_url"]["url"]) for part in parts]
        result.append([part for part in loaded if part is not None])
    return result
