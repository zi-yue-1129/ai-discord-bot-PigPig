from typing import List, Any, Dict, Optional
import asyncio
import re
from collections import OrderedDict

import discord
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage
from function import func
from llm.utils.attachment_processor import strip_turn_markers
from llm.utils.message_content import (
    QUOTED_TEXT_CHARS, all_embeds, fetch_replied_message, forwarded_text, is_forward,
    media_items, readable_text,
)


_ID_FIELD = re.compile(r"\b(User|Message)ID\s*:", re.IGNORECASE)


def _safe_name(name: Any) -> str:
    """A name that cannot close its place in the history prefix or claim another user's id."""
    return _ID_FIELD.sub(r"\1ID ", strip_turn_markers(str(name))).replace("\n", " ")


def _speaker_label(author: Any, is_own_message: bool) -> str:
    """Names the author of a message the way the model should see them.

    The bot's own label stays its plain username. Everyone else gets the name people call them
    in the server (display name) next to the username, and other bots are marked ``BOT`` so
    their words are never taken for the bot's own.

    Args:
        author: The Discord author of the message.
        is_own_message: Whether this bot wrote the message.

    Returns:
        The label placed before ``| UserID:`` in the history prefix.
    """
    if is_own_message:
        return author.name
    name = _safe_name(author.name)
    display_name = _safe_name(getattr(author, "display_name", None) or author.name)
    label = name if display_name == name else f"{display_name} ({name})"
    return f"BOT {label}" if author.bot else label


# Messages that may arrive after the one being answered before the history is read: the
# bot's own placeholder and whatever others write meanwhile. Fetched on top of the limit.
_NEWER_MESSAGE_SLACK = 5


class ShortTermMemoryProvider:
    """
    Provides short-term memory as a list of LangChain messages.

    The provider fetches recent message history from the channel and converts
    each Discord message to a LangChain HumanMessage or AIMessage.
    """

    # Channels whose history start is remembered.
    _MAX_WINDOWS = 1000

    def __init__(self, bot: Any, limit: int = 10, max_cache_size: int = 100, trim_step: Optional[int] = None):
        """
        Initialize the provider.

        Args:
            limit: maximum number of recent messages to fetch from channel.
            max_cache_size: Maximum number of attachment results to retain in the cache.
            trim_step: How many messages the history of a channel drops at once when it outgrows
                ``limit``. Between drops it starts at the same message, so a model server can reuse
                its prompt cache. None uses a third of ``limit``; 0 drops one message at a time.
        """
        if not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if not isinstance(max_cache_size, int) or max_cache_size < 0:
            raise ValueError("max_cache_size must be a non-negative integer")
        self.limit = limit
        self.max_cache_size = max_cache_size
        self.bot = bot
        self._attachment_cache: OrderedDict = OrderedDict()
        self.trim_step = limit // 3 if trim_step is None else max(0, min(int(trim_step), limit - 1))
        # channel id -> id of the oldest message of that channel's history
        self._window_start: OrderedDict = OrderedDict()

    def _select_window(self, channel_id: Any, newest_first: List[Any]) -> List[Any]:
        """Picks the history from the fetched messages (newest first) and returns it newest first.

        The history starts at the same message as last time until it would exceed ``limit``; then
        ``trim_step`` messages more than needed are dropped, leaving room for the next ones.
        """
        if not self.trim_step or channel_id is None:
            return newest_first[: self.limit]
        start = self._window_start.pop(channel_id, None)
        window = [msg for msg in newest_first if start is None or msg.id >= start]
        if start is None:
            window = window[: self.limit]
        elif len(window) > self.limit or (window and window == newest_first and window[-1].id > start
                                          and len(window) >= self.limit):
            # Too long, or the start is further back than what was fetched.
            window = window[: self.limit - self.trim_step]
        elif not window:
            window = newest_first[: self.limit]
        if window:
            self._window_start[channel_id] = window[-1].id
            if len(self._window_start) > self._MAX_WINDOWS:
                self._window_start.popitem(last=False)
        return window

    async def get(self, message: discord.Message) -> List[BaseMessage]:
        """
        Fetch recent messages and return as LangChain BaseMessage list.

        The returned order is oldest -> newest.
        """
        try:
            from llm.utils.attachment_processor import shrink_content_parts
            from addons.settings import attachment_config as _att_cfg

            # The bot posts its "..." placeholder before reading the history, and others may
            # write in the meantime. Only messages up to the one being answered are history,
            # so that message is always the newest entry; a few extra are fetched to keep
            # the configured length.
            answered_id = getattr(message, "id", None)
            fetched = [
                msg async for msg in message.channel.history(limit=self.limit + _NEWER_MESSAGE_SLACK)
            ]
            if answered_id is not None:
                fetched = [msg for msg in fetched if msg.id <= answered_id]
            history = self._select_window(getattr(message.channel, "id", None), fetched)
            history.reverse()

            # The message being answered may reply to something older than the history.
            replied = None
            if history and answered_id is not None and history[-1].id == answered_id:
                replied = await fetch_replied_message(history[-1])
            quoted = replied if replied is not None and all(m.id != replied.id for m in history) else None

            read = history + ([quoted] if quoted is not None else [])
            media, embeds = await asyncio.gather(self._load_media(read), self._load_embeds(read))

            # Older pictures are compressed harder than newer ones. All pictures of one
            # message (for example the frames of one video) get the same factor.
            with_pictures = [
                m for m in history
                if any(part.get("type") == "image_url" for part in media.get(m.id, []))
            ]
            picture_scale: dict = {}
            for rank, m in enumerate(with_pictures):
                if len(with_pictures) == 1:
                    picture_scale[m.id] = 1.0
                else:
                    low = _att_cfg.history_min_scale
                    picture_scale[m.id] = low + (1.0 - low) * rank / (len(with_pictures) - 1)

            self._limit_file_text(history, media)

            result: List[BaseMessage] = []
            for msg in history:
                content_parts = []
                content_suffix = []

                is_own_message = msg.author.id == self.bot.user.id
                content_prefix = f"{_speaker_label(msg.author, is_own_message)} | UserID:{msg.author.id} | MessageID:{msg.id}"

                # Include reactions
                if msg.reactions:
                    reactions_info = ", ".join(str(r.emoji) for r in msg.reactions)
                    content_suffix.append(f"reactions: {reactions_info}")
                # Include reference info if it's a reply
                if msg.reference and is_forward(msg):
                    content_suffix.append("forwarded from another message")
                elif msg.reference:
                    ref_text = f"reply_to: {msg.reference.message_id}"
                    ref_msg = None
                    if hasattr(msg.reference, "resolved") and isinstance(msg.reference.resolved, discord.Message):
                        ref_msg = msg.reference.resolved
                    elif hasattr(msg.reference, "cached_message") and msg.reference.cached_message:
                        ref_msg = msg.reference.cached_message
                    elif replied is not None and msg.id == answered_id:
                        ref_msg = replied

                    if ref_msg:
                        ref_author = _safe_name(ref_msg.author.name)
                        # Create a brief summary of the referenced content
                        ref_content = strip_turn_markers(readable_text(ref_msg)).replace('\n', ' ')
                        if len(ref_content) > 50:
                            ref_content = ref_content[:50] + "..."
                        ref_text = f"Replying to @{ref_author}: '{ref_content}' (MessageID:{msg.reference.message_id})"

                    content_suffix.append(ref_text)

                # Provide both Unix timestamp and human-readable time
                ts = msg.created_at.timestamp()
                human_time = msg.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')
                content_suffix.append(f"timestamp: {ts} ({human_time})")

                # The bot's own past messages keep the identity prefix (its MessageID is a
                # valid target for reactions and replies) but get no trailing metadata:
                # models imitate that suffix and leak it into new replies.
                suffix = "" if is_own_message else f" [{' | '.join(content_suffix)}]"
                cleaned_content = ""
                if msg.content:
                    cleaned_content = strip_turn_markers(
                        re.sub(rf'<@!?{self.bot.user.id}>', '', msg.content)
                    ).strip()
                body = f"<som> {cleaned_content} <eom>" if cleaned_content else "<som> <eom>"
                content_parts.append({"type": "text", "text": f"[{content_prefix}] {body}{suffix}"})

                forwarded = forwarded_text(msg)
                if forwarded:
                    content_parts.append({"type": "text", "text": forwarded})

                factor = picture_scale.get(msg.id, 1.0)
                parts = media.get(msg.id, [])
                if factor < 1.0 and any(p.get("type") == "image_url" for p in parts):
                    # Resizing and re-encoding pictures takes long enough to stall the bot.
                    parts = await asyncio.to_thread(shrink_content_parts, parts, factor)
                content_parts.extend(parts)

                content_parts.extend(embeds.get(msg.id, []))

                if quoted is not None and msg.id == answered_id:
                    content_parts.extend(self._quoted_parts(
                        quoted, media.get(quoted.id, []) + embeds.get(quoted.id, [])
                    ))

                # Only the bot's own messages are assistant turns. Other bots speak as
                # participants: as assistant turns the model would take their words as its own.
                if is_own_message:
                    result.append(AIMessage(content=content_parts))
                else:
                    # The name is only a hint: most chat templates drop it, so the speaker is
                    # also written into the text prefix above.
                    result.append(HumanMessage(
                        content=content_parts,
                        name=f"{msg.author.name}_{msg.author.id}"
                    ))

            return result
        except Exception as e:
            await func.report_error(e)
            return []

    @staticmethod
    async def _load_embeds(messages: List[Any]) -> Dict[int, List[dict]]:
        """The content parts of every embed of *messages*, by message id."""
        from llm.utils.embed_processor import load_embeds

        owners = [(msg.id, embed) for msg in messages for embed in all_embeds(msg)]
        found: Dict[int, List[dict]] = {}
        for (msg_id, _), parts in zip(owners, await load_embeds([embed for _, embed in owners])):
            found.setdefault(msg_id, []).extend(parts)
        return found

    async def _load_media(self, messages: List[Any]) -> Dict[int, List[dict]]:
        """The content parts of every file and sticker of *messages*, by message id (cached)."""
        import asyncio
        from llm.utils.attachment_processor import is_processing_failure, process_attachment, process_sticker
        from addons.settings import attachment_config as _att_cfg

        found: Dict[int, List[dict]] = {}
        tasks, mapping = [], []
        for msg in messages:
            for key, kind, item in media_items(msg):
                # A sticker's name is text, so it shows even with attachment reading switched off.
                if kind == "attachment" and not _att_cfg.enabled:
                    continue
                if key in self._attachment_cache:
                    # Move to end to mark as recently used
                    parts = self._attachment_cache.pop(key)
                    self._attachment_cache[key] = parts
                    tasks.append(None)
                    mapping.append((msg.id, key, parts))
                    continue
                if kind == "sticker":
                    tasks.append(process_sticker(item))
                else:
                    tasks.append(process_attachment(item, hint=getattr(msg, "content", None)))
                mapping.append((msg.id, key, None))

        results = iter(await asyncio.gather(*(t for t in tasks if t is not None), return_exceptions=True))
        for (msg_id, key, parts), task in zip(mapping, tasks):
            if task is not None:
                parts = next(results)
                if not isinstance(parts, list):
                    continue
                # Transient failures are not cached so they are retried next time.
                if not is_processing_failure(parts):
                    self._attachment_cache[key] = parts
                    if len(self._attachment_cache) > self.max_cache_size:
                        self._attachment_cache.popitem(last=False)
            found.setdefault(msg_id, []).extend(parts)
        return found

    @staticmethod
    def _limit_file_text(history: List[Any], media: Dict[Any, List[dict]]) -> None:
        """Keeps the text files of the whole history within one budget; the newest are kept whole."""
        from llm.utils.attachment_processor import TEXT_FILE_PREFIX, shorten_middle
        from addons.settings import attachment_config as _att_cfg

        files = getattr(_att_cfg, "text", None)
        if files is None:
            return
        left = files.history_max_chars
        for msg in reversed(history):
            parts = media.get(msg.id)
            if not parts:
                continue
            kept = []
            for part in parts:
                text = part.get("text", "")
                if part.get("type") == "text" and text.startswith(TEXT_FILE_PREFIX):
                    if len(text) > left:
                        head = text.split("\n", 1)[0]
                        part = {"type": "text", "text": (
                            shorten_middle(text, left) if left >= 500
                            else f"{head}\n[Contents left out: newer files fill the space]"
                        )}
                    left -= len(part["text"])
                    left = max(left, 0)
                kept.append(part)
            media[msg.id] = kept

    def _quoted_parts(self, quoted: Any, media: List[dict]) -> List[dict]:
        """The replied-to message in full, for when it is older than the history."""
        from llm.utils.attachment_processor import shorten_middle

        is_own = quoted.author.id == self.bot.user.id
        content = strip_turn_markers(quoted.content or "").strip()
        text = shorten_middle(content, QUOTED_TEXT_CHARS) if content else "(no text)"
        forwarded = forwarded_text(quoted)
        if forwarded:
            text = f"{text}\n{forwarded}"
        created = getattr(quoted, "created_at", None)
        when = f" | {created.strftime('%Y-%m-%d %H:%M:%S UTC')}" if created else ""
        parts = [{"type": "text", "text": (
            "[The message being replied to (older than the history above), from "
            f"{_speaker_label(quoted.author, is_own)} | UserID:{quoted.author.id} | MessageID:{quoted.id}{when}]\n{text}"
        )}]
        parts.extend(media)
        parts.append({"type": "text", "text": "[End of the replied-to message]"})
        return parts
