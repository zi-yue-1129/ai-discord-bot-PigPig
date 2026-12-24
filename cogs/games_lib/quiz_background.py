"""Server and channel background shown to the quiz writer next to the memory a question is about.

The background only helps the model understand the memory and pick real wrong options. It is
treated as data: delimiters are stripped, lines naming a hidden member are dropped and the
length is capped, so it cannot carry instructions or private names into a prompt.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .quiz import normalise_quiz_text

NEIGHBOUR_MEMORIES = 3
NEIGHBOUR_EXCERPT_CHARS = 150
_DELIMITER_RE = re.compile(r"[<>]{2,}")
_SPACES_RE = re.compile(r"[ \t　]+")


@dataclass(frozen=True)
class QuizKnowledge:
    """Shared notes about the server and its channels (inside jokes, relationships, events).

    Attributes:
        guild: The server-wide note, if any.
        channels: Channel-level notes keyed by channel ID; only channels the quiz may show.
    """

    guild: str = ""
    channels: Mapping[str, str] | None = None


def clean_background_text(text: Any, banned: Iterable[str], limit: int) -> str:
    """Return ``text`` as safe prompt data.

    Args:
        text: Raw note or memory text.
        banned: Normalised names of hidden members; any line naming one is dropped.
        limit: Most characters kept.

    Returns:
        Single-spaced text without prompt delimiters, cut to ``limit`` characters.
    """
    if not text or limit <= 0:
        return ""
    banned = [name for name in banned if name]
    lines = []
    for line in str(text).splitlines():
        line = _SPACES_RE.sub(" ", _DELIMITER_RE.sub(" ", line)).strip()
        if line and not any(name in normalise_quiz_text(line) for name in banned):
            lines.append(line)
    return " / ".join(lines)[:limit]


def compose_background(
    memory: Any,
    neighbours: Sequence[Any],
    knowledge: QuizKnowledge,
    banned: Sequence[str],
    limit: int,
) -> str:
    """Build the background for one memory: server note, channel note and nearby memories of the channel.

    Args:
        memory: The memory the question is about (never repeated in its own background).
        neighbours: Other usable, shareable memories (the caller has already applied privacy rules).
        knowledge: Server and channel notes.
        banned: Normalised names of hidden members.
        limit: Overall character budget; 0 disables the background.

    Returns:
        Labelled background text of at most ``limit`` characters, or an empty string.
    """
    if limit <= 0:
        return ""
    channel_id = str((memory.metadata or {}).get("channel_id") or "")
    share = max(limit // 3, 1)
    parts = []
    if knowledge.guild:
        parts.append("Server notes: " + clean_background_text(knowledge.guild, banned, share))
    channel_note = (knowledge.channels or {}).get(channel_id, "")
    if channel_note:
        parts.append("Channel notes: " + clean_background_text(channel_note, banned, share))
    nearby = []
    for other in neighbours:
        if other is memory or str((other.metadata or {}).get("channel_id") or "") != channel_id:
            continue
        excerpt = clean_background_text(other.content, banned, NEIGHBOUR_EXCERPT_CHARS)
        if excerpt:
            nearby.append(excerpt)
        if len(nearby) >= NEIGHBOUR_MEMORIES:
            break
    if nearby:
        parts.append("Other memories of this channel: " + " | ".join(nearby))
    return "\n".join(part for part in parts if part.split(": ", 1)[-1])[:limit]
