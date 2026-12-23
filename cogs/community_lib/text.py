"""Text helpers for community posts."""

from __future__ import annotations

import re

# Escaped characters and code spans, where ``||`` is not a spoiler marker.
_NOT_MARKDOWN = re.compile(r"\\.|(`+).*?\1", re.DOTALL)


def cut(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters; a spoiler the cut runs through stays hidden."""
    if len(text) <= limit:
        return text
    # Room for the "…" and a closing marker; a marker cut in half is dropped.
    piece = text[: limit - 3].rstrip("|")
    open_spoiler = _NOT_MARKDOWN.sub("", piece).count("||") % 2
    return piece + "…" + ("||" if open_spoiler else "")
