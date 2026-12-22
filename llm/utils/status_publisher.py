"""Status texts ("analyzing", "thinking", tool names) shown without holding up the reply.

Editing a Discord message takes a round trip, and the model does not need to wait for it. The
texts are written by one background task, newest last, and :meth:`StatusPublisher.flush` is
awaited before anything else edits the same message, so a late status never overwrites the reply.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Optional

from addons.logging import get_logger
from llm.utils.send_message import safe_edit_message

logger = get_logger(server_id="Bot", source=__name__)


class StatusPublisher:
    """Writes status texts into one message in the background."""

    def __init__(self, message: Any) -> None:
        """Args:
            message: The placeholder reply that shows the status.
        """
        self._message = message
        self._next: Optional[str] = None
        self._worker: Optional[asyncio.Task] = None

    def show(self, text: str) -> None:
        """Shows ``text`` soon. A text still waiting behind a running edit is replaced by it.

        Args:
            text: The status text.
        """
        self._next = text
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._write())

    async def _write(self) -> None:
        while self._next is not None:
            text, self._next = self._next, None
            try:
                await safe_edit_message(self._message, text)
            except Exception:
                # A status text is a courtesy; the reply is produced without it.
                logger.error("Could not show the status text", exc_info=True)

    async def flush(self) -> None:
        """Waits until every status text asked for so far has been written."""
        if self._worker is not None:
            await asyncio.shield(self._worker)

    async def before_first_token(self, stream: AsyncIterator) -> AsyncIterator:
        """Passes a model stream through, finishing the status edits before its first item.

        The model is asked right away; only showing its answer waits for the status edit.

        Args:
            stream: The model stream. It is closed when this one is.

        Yields:
            The items of ``stream``.
        """
        flushed = False
        try:
            async for item in stream:
                if not flushed:
                    await self.flush()
                    flushed = True
                yield item
        finally:
            # An empty or failed stream is followed by an edit of the same message too.
            if not flushed:
                await self.flush()
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
