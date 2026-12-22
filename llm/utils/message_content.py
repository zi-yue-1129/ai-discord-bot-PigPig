"""What a Discord message says beyond its plain text: forwards, stickers, files and replies.

A forwarded message has no content of its own (the forwarded text sits in a snapshot), and a
message that is only a sticker or a file has none either, so reading ``message.content`` alone
makes all of these look empty.
"""
from __future__ import annotations

from typing import Any, List, Optional

import discord

from llm.utils.attachment_processor import shorten_middle, strip_turn_markers

# Longest forwarded or replied-to text given to the model.
QUOTED_TEXT_CHARS = 2000


def snapshots(message: Any) -> list:
    """The forwarded messages carried by *message* (empty for an ordinary one)."""
    return list(getattr(message, "message_snapshots", None) or [])


def is_forward(message: Any) -> bool:
    """Whether *message* is a forward; its ``reference`` then points at the original, not at a reply."""
    reference = getattr(message, "reference", None)
    forward = getattr(discord.MessageReferenceType, "forward", None)
    return forward is not None and getattr(reference, "type", None) == forward


def all_attachments(message: Any) -> list:
    """The message's own files and those of what it forwards."""
    found = list(getattr(message, "attachments", None) or [])
    for snapshot in snapshots(message):
        found.extend(getattr(snapshot, "attachments", None) or [])
    return found


def all_stickers(message: Any) -> list:
    """The message's own stickers and those of what it forwards."""
    found = list(getattr(message, "stickers", None) or [])
    for snapshot in snapshots(message):
        found.extend(getattr(snapshot, "stickers", None) or [])
    return found


def all_embeds(message: Any) -> list:
    """The message's own embeds and those of what it forwards."""
    found = list(getattr(message, "embeds", None) or [])
    for snapshot in snapshots(message):
        found.extend(getattr(snapshot, "embeds", None) or [])
    return found


def forwarded_text(message: Any) -> str:
    """The text of what *message* forwards, marked as forwarded; empty for an ordinary message."""
    texts = []
    for snapshot in snapshots(message):
        content = strip_turn_markers(getattr(snapshot, "content", "") or "").strip()
        if content:
            texts.append(f"[Forwarded message] {shorten_middle(content, QUOTED_TEXT_CHARS)}")
    return "\n".join(texts)


def readable_text(message: Any) -> str:
    """One text for places that only take text (summaries): content, forwards, sticker and file names."""
    pieces = [(getattr(message, "content", "") or "").strip(), forwarded_text(message)]
    pieces.extend(f"[Sticker: {getattr(s, 'name', '?')}]" for s in all_stickers(message))
    pieces.extend(f"[File: {getattr(a, 'filename', '?')}]" for a in all_attachments(message))
    return "\n".join(piece for piece in pieces if piece)


async def fetch_replied_message(message: Any) -> Optional[Any]:
    """The message *message* replies to, or None (not a reply, deleted, or not readable).

    Only a reply within the same channel is followed, so nothing is pulled in from elsewhere.
    """
    reference = getattr(message, "reference", None)
    if reference is None or is_forward(message) or not getattr(reference, "message_id", None):
        return None
    channel = getattr(message, "channel", None)
    channel_id = getattr(reference, "channel_id", None)
    if channel_id is not None and channel_id != getattr(channel, "id", None):
        return None
    for attribute in ("resolved", "cached_message"):
        found = getattr(reference, attribute, None)
        if found is not None and hasattr(found, "content") and hasattr(found, "author"):
            return found
    fetch = getattr(channel, "fetch_message", None)
    if fetch is None:
        return None
    try:
        return await fetch(reference.message_id)
    except discord.HTTPException:
        return None


def media_items(message: Any) -> List[tuple]:
    """``(cache key, kind, object)`` for every file and sticker of *message*, forwards included."""
    items = [(attachment.id, "attachment", attachment) for attachment in all_attachments(message)]
    items.extend(
        (("sticker", sticker.id), "sticker", sticker) for sticker in all_stickers(message)
    )
    return items
