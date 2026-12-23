# MIT License
# Copyright (c) 2024 starpig1129

"""Simplified message sender module for Discord bot GPT responses.

This module handles message generation with language conversion, 
channel-level system prompts, and basic message reply functionality.
"""

import asyncio
import bisect
from addons.logging import get_logger
import time
from typing import Any, Callable, List, Optional, Union, Tuple, AsyncIterator, Iterator

import discord
import opencc

from function import func
from llm.utils.reply_sanitizer import is_filler_only, sanitize_reply, strip_tool_text
from llm.utils.repetition_guard import MAX_REPLY_CHARS, RepetitionGuard


# Constants
_ALLOWED_MENTIONS = discord.AllowedMentions(
    users=True,
    roles=False,
    everyone=False,
    replied_user=True
)

_UPDATE_INTERVAL = 0.5  # Update message rate limit
_HARD_LIMIT = 2000  # Hard limit for Discord message length
_MAX_RETRIES = 3  # Maximum number of retry attempts
_SPLIT_LENGTH = 1900  # Where a longer text is cut; language conversion can add a few characters
_DELETE_TIMEOUT = 5.0  # Seconds to wait for the deletion of a failed reply's extra message
_CUT_NOTICE = '…'  # Appended to a reply that was cut short
_STREAM_CLOSE_TIMEOUT = 5.0  # Seconds to wait for a cut model stream to close
_RAW_LOG_CHARS = 500  # How much of an unpostable model output is logged

# Tags around text that is never shown: True opens a hidden block, False closes it.
# Besides reasoning, this covers tool calls a model writes as text when its server
# does not parse them (Qwen/Hermes style and Gemma style), and the internal block of
# tool results if the model copies it.
_HIDDEN_TAGS = {
    '<thinking>': True, '</thinking>': False,
    '<think>': True, '</think>': False,
    '<tool_call>': True, '</tool_call>': False,
    '<|tool_call>': True, '<tool_call|>': False,
    '<tool_response>': True, '</tool_response>': False,
    '<|tool_response>': True, '<tool_response|>': False,
    '<tool_results>': True, '</tool_results>': False,
    '<tool_code>': True, '</tool_code>': False,
    # The inner part of a Qwen tool call when its opening <tool_call> was lost.
    '<function=': True, '</function>': False,
}
_ALL_TAGS = (*_HIDDEN_TAGS, '<som>', '</som>', '<eom>', '</eom>')

# The node of a LangChain agent that runs the reply model.
_REPLY_MODEL_NODE = 'model'


def _is_reply_model_token(metadata: Any) -> bool:
    """Tells whether a streamed token comes from the reply model itself.

    Tokens without LangGraph metadata (plain model streams) count as the reply.
    """
    if not isinstance(metadata, dict):
        return True
    node = metadata.get('langgraph_node')
    return node is None or node == _REPLY_MODEL_NODE


# Logger
_logger = get_logger(server_id="Bot", source="llm.send_message")


class EmptyReplyError(Exception):
    """The model's reply had no postable text and no tool call, and nothing was posted.

    Raised instead of posting the empty-reply fallback when the caller will ask again.

    Attributes:
        finish_reason: Why the model stopped (``stop``, ``length``, ...), or None if not reported.
        output_tokens: Tokens the model produced, or None if the server did not report usage.
        raw_output: The model's raw text output.
    """

    def __init__(self, finish_reason: Optional[str], output_tokens: Optional[int], raw_output: str) -> None:
        super().__init__(
            f"Empty reply (finish_reason={finish_reason}, output_tokens={output_tokens})"
        )
        self.finish_reason = finish_reason
        self.output_tokens = output_tokens
        self.raw_output = raw_output


# Language converters (compiled once)
_CONVERTERS = {
    'zh_TW': opencc.OpenCC('s2twp'),  # Simplified to Traditional Chinese
    'zh_CN': opencc.OpenCC('tw2sp'),  # Traditional to Simplified Chinese
    'en_US': None,  # English doesn't need conversion
    'ja_JP': None,  # Japanese doesn't need conversion
}


def get_converter(lang: str) -> Optional[opencc.OpenCC]:
    """Gets appropriate converter based on language.
    
    Args:
        lang: Language code (e.g., 'zh_TW', 'zh_CN', 'en_US', 'ja_JP').
    
    Returns:
        OpenCC converter instance or None if conversion is not needed.
    """
    return _CONVERTERS.get(lang, _CONVERTERS['zh_TW'])


def _sanitize_response(text: str) -> str:
    """Sanitizes response text to prevent accidental Discord mentions.
    
    Args:
        text: Text content to sanitize.
    
    Returns:
        Sanitized safe text with @everyone and @here replaced.
    """
    if not text:
        return text
    
    # Replace @everyone and @here with safe versions
    sanitized = text.replace('@everyone', '＠everyone')
    sanitized = sanitized.replace('@here', '＠here')
    
    return sanitized


async def safe_edit_message(
    message: discord.Message,
    content: str,
    max_retries: int = _MAX_RETRIES
) -> bool:
    """Safely edits a Discord message with retry logic.
    
    Args:
        message: Discord message to edit.
        content: New content for the message.
        max_retries: Maximum number of retry attempts.
        
    Returns:
        True if message was successfully edited, False if content was empty or other issues.
        
    Raises:
        discord.errors.HTTPException: If all retry attempts fail.
    """
    # Ensure content is not empty after sanitization
    sanitized_content = _sanitize_response(content)
    if not sanitized_content or not sanitized_content.strip():
        _logger.warning('Attempted to edit message with empty content')
        return False
        
    for attempt in range(max_retries):
        try:
            await message.edit(
                content=sanitized_content,
                allowed_mentions=_ALLOWED_MENTIONS
            )
            return True
        except discord.errors.NotFound:
            _logger.warning(
                f'Message not found during edit attempt {attempt + 1}'
            )
            return False
        except discord.errors.HTTPException as exc:
            if attempt < max_retries - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
            else:
                raise exc
    
    # This should never be reached, but for type safety
    return False


async def _safe_send_message(
    channel: discord.abc.Messageable,
    content: str,
    files: Optional[List[discord.File]] = None,
    max_retries: int = _MAX_RETRIES
) -> discord.Message:
    """Safely sends a Discord message with retry logic.
    
    Args:
        channel: Discord channel to send message to.
        content: Message content.
        files: Optional list of files to attach.
        max_retries: Maximum number of retry attempts.
    
    Returns:
        Sent Discord message.
        
    Raises:
        discord.errors.HTTPException: If all retry attempts fail.
        ValueError: If content is empty after sanitization.
    """
    # Ensure content is not empty after sanitization
    sanitized_content = _sanitize_response(content)
    if not sanitized_content or not sanitized_content.strip():
        _logger.warning('Attempted to send message with empty content')
        raise ValueError('Cannot send empty message content')
    
    # Convert files list to sequence for Discord API
    files_sequence = files if files is not None else []
    
    for attempt in range(max_retries):
        try:
            return await channel.send(
                content=sanitized_content,
                files=files_sequence,
                allowed_mentions=_ALLOWED_MENTIONS
            )
        except discord.errors.HTTPException as exc:
            if attempt < max_retries - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
            else:
                raise exc
    
    # This should never be reached, but for type safety
    raise RuntimeError('Failed to send message after all retry attempts')


def _get_processing_message(
    message: discord.Message,
    lang_manager,
    message_type: str = 'processing'
) -> str:
    """Gets localized processing message.
    
    Args:
        message: Discord message containing guild information.
        lang_manager: Language manager instance for translations.
        message_type: Type of processing message ('processing' or 'continuation').
        
    Returns:
        Localized processing message string.
    """
    default_messages = {
        'processing': '處理中...',
        'continuation': '繼續輸出中...'
    }
    
    if not (message and message.guild and lang_manager):
        return default_messages.get(message_type, '處理中...')
    
    try:
        return lang_manager.translate(
            str(message.guild.id),
            'system',
            'chat_bot',
            'responses',
            message_type
        )
    except Exception:
        _logger.error(
            f'LanguageManager.translate failed, using default {message_type} message'
        )
        return default_messages.get(message_type, '處理中...')


async def _close_model_stream(streamer: AsyncIterator) -> None:
    """Closes a model stream that is no longer read so the server stops generating.

    Args:
        streamer: The token stream; plain iterators without ``aclose`` are left alone.
    """
    close = getattr(streamer, 'aclose', None)
    if close is None:
        return
    try:
        await asyncio.wait_for(close(), timeout=_STREAM_CLOSE_TIMEOUT)
    except Exception:
        # The reply has already been cut and is sent as is; a stream that will not close
        # must not lose it, and the surrounding model timeout still ends the generation.
        _logger.error('Failed to close the model stream after cutting a runaway reply', exc_info=True)


async def _delete_messages(messages: List[discord.Message]) -> None:
    """Deletes the extra messages of a reply that failed; the next try writes the reply again."""
    while messages:
        try:
            await asyncio.wait_for(messages.pop().delete(), timeout=_DELETE_TIMEOUT)
        except (discord.errors.HTTPException, asyncio.TimeoutError):
            _logger.warning('Could not delete an extra message of a failed reply', exc_info=True)


def _split_block(block: str, shown_length: Callable[[str], int]) -> Tuple[str, str]:
    """Cuts reply text that is too long for one message: (what fits, the rest).

    Args:
        block: The text; ``shown_length(block)`` is over the Discord limit.
        shown_length: How long a piece is as Discord shows it (after language conversion).
    """
    cut = min(len(block) - 1, _SPLIT_LENGTH)
    while cut > 1 and shown_length(block[:cut]) > _HARD_LIMIT:
        cut -= max(1, cut // 10)
    # A line end near the cut reads better than the middle of a sentence.
    line_end = block.rfind('\n', cut // 2, cut)
    if line_end > 0:
        cut = line_end + 1
    return block[:cut], block[cut:]


async def _process_token_stream(
    streamer: AsyncIterator,
    converter: Optional[opencc.OpenCC],
    current_message: discord.Message,
    channel: discord.abc.Messageable,
    message: discord.Message,
    lang_manager,
    update_interval: float = _UPDATE_INTERVAL,
    tools: Optional[List[Any]] = None,
    inactivity_timeout: float = 15.0,  # Default inactivity timeout
    empty_fallback: bool = True,
    first_token_timeout: float = 0.0,
    continuations: Optional[List[discord.Message]] = None,
) -> Tuple[str, discord.Message]:
    """Processes token stream and updates Discord messages based on time interval.
    
    Args:
        streamer: Token stream (async or sync iterator).
        converter: OpenCC converter for language conversion.
        current_message: Current Discord message being edited.
        channel: Discord channel for sending messages.
        message: Original Discord message for context.
        lang_manager: Language manager for translations.
        update_interval: Time interval (seconds) between message updates.
        tools: The tools the model was given. The agent runs the ones it calls; their names
            are used to hide calls the model wrote as text instead.
        inactivity_timeout: Max seconds to wait between tokens before raising TimeoutError.
        empty_fallback: When the reply has no postable text and no tool call, post the
            fallback text (True) or raise ``EmptyReplyError`` without posting (False).
        first_token_timeout: Max seconds to wait for the first token, when shorter than
            ``inactivity_timeout``; 0 means no separate limit.
        continuations: Collects the extra messages sent for a reply over Discord's limit.
        
    Returns:
        Tuple of (full message result with markers, final Discord message).

    Raises:
        EmptyReplyError: The reply was empty and ``empty_fallback`` is False.
    """
    message_result = ''  # Full accumulated result (including ALL tokens and markers)
    display_content = ''  # Filtered content for Discord (only between markers)
    current_block = ''  # Current message block content for Discord
    last_update_time = 0  # Initialize to 0 to allow immediate first update
    pending_content = ''  # Content waiting to be sent to Discord
    is_capturing = False  # Only capture content between <som> and <eom> markers
    intermediate_content = '' # Buffer for content between <eom> and next <som> or <eom>
    is_in_thinking = False  # True inside a hidden block: reasoning or tool-call text (_HIDDEN_TAGS)
    
    # Tool calls the model asked for. The agent's own tool node runs them; they are only
    # tracked here to know that a reply without text was still a real answer.
    tool_call_chunks = []
    finish_reason: Optional[str] = None  # As reported by the model server, for the empty-reply log
    output_tokens: Optional[int] = None
    # Calls of these tools written as text ("[add_reaction: 👍]") are never shown.
    tool_names = tuple(name for name in (getattr(tool, 'name', '') for tool in tools or ()) if name)
    last_shown = ''  # What the current Discord message shows now

    def render(block: str, final: bool) -> str:
        """Turns a block of reply text into what Discord shows."""
        shown = strip_tool_text(block, tool_names, partial=not final)
        return converter.convert(shown) if converter else shown

    async def should_update() -> bool:
        """Check if enough time has passed since last update."""
        return time.time() - last_update_time >= update_interval
    
    async def continue_in_new_message() -> bool:
        """Sends the message in which the rest of the reply goes; False when it can't be sent."""
        nonlocal current_message, last_shown
        try:
            current_message = await _safe_send_message(
                channel, _get_processing_message(message, lang_manager, 'continuation')
            )
        except Exception as e:
            _logger.error(f'Failed to send continuation message: {e}')
            return False
        if continuations is not None:
            continuations.append(current_message)
        last_shown = ''
        return True

    async def update_message(final: bool = False):
        """Update Discord message with current content.

        Args:
            final: True for the last update: text held back while streaming (an open
                bracket that could still become a tool call) is settled now.
        """
        nonlocal last_update_time, pending_content, current_block, current_message, last_shown
        
        if not pending_content and not final:
            return
        
        current_block += pending_content
        converted = render(current_block, final)
        
        # Ensure converted content is not empty after sanitization
        if not converted or not converted.strip():
            # Downgraded to INFO as this is common during thinking/reasoning phase
            _logger.info('Update message skipped - converted content is empty')
            pending_content = ''
            return

        # A reply that is only dots so far is not posted: the placeholder stays until real
        # text arrives. The whole reply is judged, so a continuation block may end in dots.
        if is_filler_only(strip_tool_text(display_content, tool_names)):
            pending_content = ''
            return
        
        # Check if message exceeds Discord limit
        if len(converted) > _HARD_LIMIT:
            def shown_length(text: str) -> int:
                return len(render(text, True))

            if last_shown:
                # What the current message shows stays; the new text starts another one.
                if not await continue_in_new_message():
                    pending_content = ''
                    return
                current_block = pending_content
            # One update can bring more text than a message holds (a slow edit, a big chunk).
            while len(render(current_block, final)) > _HARD_LIMIT:
                current_block, rest = _split_block(current_block, shown_length)
                shown_head = render(current_block, True)
                if shown_head.strip():
                    await safe_edit_message(current_message, shown_head)
                    last_shown = shown_head
                if rest.strip() and last_shown and not await continue_in_new_message():
                    pending_content = ''
                    return
                current_block = rest
            converted = render(current_block, final)
            # Re-check converted content after language conversion
            if not converted or not converted.strip():
                _logger.info('Continuation message skipped - converted content is empty')
                pending_content = ''
                return
        
        # Update the message only if we have valid content that changed
        if converted and converted.strip() and converted != last_shown:
            success = await safe_edit_message(current_message, converted)
            if success:
                last_shown = converted
            else:
                _logger.warning('Failed to edit message with current content')
        
        pending_content = ''
        last_update_time = time.time()
    
    # Buffer for handling split tags
    tag_buffer = ''
    markers_detected = False  # Track if any <som> or <eom> markers were found
    
    def extract_display_content(token_str: str) -> str:
        """Extract content that should be displayed on Discord.

        Args:
            token_str: Current token string.

        Returns:
            Content to display. If markers are present, only content between
            <som> and <eom> is returned. If no markers detected, all content
            is passed through. Content inside <think>...</think> blocks is
            always suppressed to prevent reasoning process from leaking to Discord.
        """
        nonlocal is_capturing, tag_buffer, markers_detected, intermediate_content, is_in_thinking

        # Prepend any buffered content
        current_str = tag_buffer + token_str
        tag_buffer = ''

        display_str = ''
        i = 0
        while i < len(current_str):
            # Check for potential start of a tag
            if current_str[i] == '<':
                # Check if it's a complete tag
                remaining = current_str[i:]
                # Reasoning and tool-call blocks are never shown, wherever they appear.
                hidden_tag = next((tag for tag in _HIDDEN_TAGS if remaining.startswith(tag)), None)
                if hidden_tag is not None:
                    is_in_thinking = _HIDDEN_TAGS[hidden_tag]
                    i += len(hidden_tag)
                    continue
                if remaining.startswith('<som>'):
                    markers_detected = True
                    # Reset thinking state — <som> always starts the displayable response
                    is_in_thinking = False
                    if intermediate_content:
                        display_str += intermediate_content
                        intermediate_content = ''
                    is_capturing = True
                    i += 5
                    continue
                elif remaining.startswith('</som>'):
                    is_capturing = False
                    i += 6
                    continue
                elif remaining.startswith('<eom>'):
                    markers_detected = True
                    if intermediate_content:
                        display_str += intermediate_content
                        intermediate_content = ''
                    is_capturing = False
                    i += 5
                    continue
                elif remaining.startswith('</eom>'):
                    is_capturing = False
                    i += 6
                    continue

                # Check if it could be a partial tag (e.g., "<s" as prefix of "<som>")
                if any(tag.startswith(remaining) for tag in _ALL_TAGS):
                    # If the start of a tag is detected but not yet complete, buffer it
                    tag_buffer = remaining
                    break

            # Always skip content inside thinking blocks
            if is_in_thinking:
                i += 1
                continue

            # Capture content based on state
            if is_capturing:
                display_str += current_str[i]
            elif markers_detected:
                # If we've seen markers but are not currently capturing (e.g. after an <eom>),
                # buffer the content in case it's followed by another <som> (intermediate content)
                intermediate_content += current_str[i]

            i += 1

        return display_str

    # Safety gate against a model that never stops: a loop of repeated text or a reply far
    # longer than any chat message is cut, and the model stream is closed.
    guard = RepetitionGuard()
    raw_marks: List[int] = []  # len(message_result) after each text token
    shown_marks: List[int] = []  # len(display_content) after the same token
    output_cut = False

    def cut_output_after(raw_keep: int) -> None:
        """Drops everything the model produced after ``raw_keep`` raw characters.

        The cut falls on the end of the token that contains ``raw_keep``, so the text
        already shown in Discord is trimmed by whole tokens.
        """
        nonlocal message_result, display_content, pending_content, current_block
        mark = min(bisect.bisect_left(raw_marks, raw_keep), len(raw_marks) - 1)
        excess = len(display_content) - shown_marks[mark]
        message_result = message_result[:raw_marks[mark]]
        display_content = display_content[:shown_marks[mark]]
        from_pending = min(excess, len(pending_content))
        pending_content = pending_content[:len(pending_content) - from_pending]
        from_block = min(excess - from_pending, len(current_block))
        current_block = current_block[:len(current_block) - from_block]

    try:
        # Wrap the async iterator with inactivity timeout
        async def _stream_with_timeout(it, timeout):
            limit = min(first_token_timeout, timeout) if first_token_timeout > 0 else timeout
            while True:
                try:
                    # wait_for works on the coroutine returned by __anext__
                    item = await asyncio.wait_for(it.__anext__(), timeout=limit)
                    limit = timeout
                    yield item
                except StopAsyncIteration:
                    break

        timed_stream = _stream_with_timeout(streamer, inactivity_timeout)
        async for token in timed_stream:
            # The token is actually (token, metadata) if it was from streamer
            # Depending on how the iterator is structured. 
            # Looking at previous code, it seems the streamer yields (token, metadata)
            # BUT wait, the previous code was `async for token, metadata in streamer:`
            # If I yield it from _stream_with_timeout, it becomes a single value (tuple)
            
            # Since I can't be 100% sure of the tuple structure without more context,
            # let's adapt:
            if isinstance(token, tuple) and len(token) >= 1:
                metadata = token[1] if len(token) > 1 else None
                token_obj = token[0]
            else:
                token_obj = token
                metadata = None

            # Only process streaming chunks from the model (AIMessageChunk).
            # Middleware-injected full AIMessage objects (e.g. "Model call limits exceeded")
            # and ToolMessage / HumanMessage objects must be skipped — they are not part of
            # the model's response and would otherwise trigger the fallback path with
            # irrelevant content.
            from langchain_core.messages import AIMessageChunk as _AIMessageChunk
            if not isinstance(token_obj, _AIMessageChunk):
                continue
            # A tool that calls a model itself (a writer, a judge) streams its tokens
            # through the same "messages" stream, tagged with the tool node. Only the
            # reply model's own node is the reply.
            if not _is_reply_model_token(metadata):
                continue

            reported_finish = (token_obj.response_metadata or {}).get('finish_reason')
            if reported_finish:
                finish_reason = reported_finish
            if token_obj.usage_metadata:
                output_tokens = token_obj.usage_metadata.get('output_tokens', output_tokens)

            # Extract text token
            if hasattr(token_obj, "content") and token_obj.content:
                # token_obj.content may be a plain string or a list of content
                # blocks (e.g. [{'type': 'text', 'text': '...', 'index': 0}]),
                # which some OpenAI-compatible backends (e.g. vLLM with
                # --enable-auto-tool-choice) emit even for plain text deltas.
                # AIMessageChunk.text normalizes both shapes into plain text.
                token_str = token_obj.text
                
                # Always accumulate to message_result (complete output)
                message_result += token_str
                
                # Extract display content (filtered for Discord)
                display_str = extract_display_content(token_str)

                if display_str:
                    display_content += display_str
                    pending_content += display_str
                raw_marks.append(len(message_result))
                shown_marks.append(len(display_content))

                # Safety gate: stop reading a model that loops or never ends.
                loop = guard.feed(token_str)
                if loop is not None:
                    _logger.warning(
                        f'Model output is a loop of {loop.period} character(s); cutting the reply '
                        f'after {loop.keep_length} characters'
                    )
                    cut_output_after(loop.keep_length)
                    output_cut = True
                    break
                if len(display_content) > MAX_REPLY_CHARS:
                    _logger.warning(
                        f'Model reply exceeds {MAX_REPLY_CHARS} characters; cutting it'
                    )
                    cut_output_after(raw_marks[-2] if len(raw_marks) > 1 else 0)
                    output_cut = True
                    break

                if display_str:
                    # Update message if enough time has passed
                    if await should_update():
                        await update_message()
                
                # Check if we have finished capturing (eom encountered)
                # We can check is_capturing flag, but we need to be careful about
                # the state transition. If we were capturing and now we are not,
                # and the buffer is empty (meaning we fully processed <eom>), then we are done.
                if not is_capturing and not tag_buffer and '<eom>' in message_result:
                     pass # We don't break immediately to allow tool calls to be processed if they come after
            
            # Capture tool call chunks
            if hasattr(token_obj, "tool_call_chunks") and token_obj.tool_call_chunks:
                tool_call_chunks.extend(token_obj.tool_call_chunks)
        
        if output_cut:
            await timed_stream.aclose()
            await _close_model_stream(streamer)
            if display_content.strip():
                display_content += _CUT_NOTICE
                pending_content += _CUT_NOTICE
            if '<som>' in message_result and '<eom>' not in message_result:
                message_result += '<eom>'

        # Send any remaining content and settle what was held back while streaming
        if pending_content or current_block:
            await update_message(final=True)
            
        # Fallback: If no content was displayed but we have raw result, the model
        # ignored the <som>/<eom> protocol (e.g. forgot "<som>" or appended metadata
        # after "<eom>"). Send only what survives sanitising; never the raw output.
        fallback_text = ''
        if not display_content and message_result and message_result.strip():
            if markers_detected:
                _logger.warning("Model used markers but all content was outside them. Applying fallback.")
            else:
                _logger.warning("Model output without <som>/<eom> markers. Applying fallback with cleanup.")

            fallback_text = sanitize_reply(message_result, tool_names=tool_names)
            if is_filler_only(fallback_text):
                fallback_text = ''
            if not fallback_text:
                _logger.warning(
                    "Model output had nothing postable after sanitising; nothing is sent from it. "
                    f"Raw output (first {_RAW_LOG_CHARS} chars): {message_result[:_RAW_LOG_CHARS]!r}"
                )
            else:
                # Truncate to the hard limit in the fallback path.
                # The fallback only fires when the model ignores the <som>/<eom> format.
                # Creating continuation messages here would spam the channel — a single
                # (possibly truncated) message is far better than multiple partial ones.
                if len(fallback_text) > _HARD_LIMIT:
                    fallback_text = fallback_text[: _HARD_LIMIT - 1] + "…"
                pending_content = fallback_text
                await update_message(final=True)

        # Check if we have any content after all processing
        # Allow either text content OR tool calls (or both)
        visible_text = strip_tool_text(display_content, tool_names).strip()
        if is_filler_only(visible_text):
            _logger.warning(f"Model reply was only dots; not posted: {visible_text[:_RAW_LOG_CHARS]!r}")
            visible_text = ''
        has_text_content = bool(visible_text or fallback_text.strip())
        has_tool_calls = len(tool_call_chunks) > 0
        
        if not has_text_content and not has_tool_calls:
            if not empty_fallback:
                # Nothing was posted (all text was hidden); the caller asks the model again.
                _logger.warning(
                    f"Generated response is empty and no tools were called (finish_reason={finish_reason}, "
                    f"output_tokens={output_tokens}). Raw output (first {_RAW_LOG_CHARS} chars): "
                    f"{message_result[:_RAW_LOG_CHARS]!r}"
                )
                raise EmptyReplyError(finish_reason, output_tokens, message_result)
            # Instead of raising ValueError (which triggers crash loops), provide a silent fallback
            _logger.warning(
                "Generated response is empty and no tools were called. Applying fallback. "
                f"(finish_reason={finish_reason}, output_tokens={output_tokens}) "
                f"Raw output (first {_RAW_LOG_CHARS} chars): {message_result[:_RAW_LOG_CHARS]!r}"
            )
            
            # Fallback message content (localized if possible, otherwise simple)
            fallback = "..."
            if lang_manager:
                try:
                    # Generic "I don't know what to say" or just "..."
                    fallback = lang_manager.translate(
                        str(message.guild.id) if message.guild else "0",
                        "system", "chat_bot", "responses", "empty_fallback"
                    )
                    if "Translation not found" in fallback or "TRANSLATION_ERROR" in fallback:
                         fallback = "..."
                except Exception:
                    fallback = "..."
            
            # Whatever the block held was hidden (only tool text), so the fallback stands alone.
            current_block = ''
            display_content = ''
            pending_content = fallback
            await update_message(final=True)
            message_result = fallback
        
        # If we only have tool calls but no text content, delete the "processing" message
        if has_tool_calls and not has_text_content:
            try:
                if current_message:
                    await current_message.delete()
                    _logger.info("Deleted processing message after tool-only response")
            except Exception as e:
                _logger.warning(f"Failed to delete processing message: {e}")
        
        return message_result, current_message
    
    except EmptyReplyError:
        raise
    except Exception as exc:
        _logger.error(f'Error in token stream processing: {exc}')
        # Try to send any accumulated content before raising
        if pending_content:
            try:
                await update_message()
            except Exception as update_exc:
                _logger.error(f'Failed to send final update: {update_exc}')
        raise



async def send_message(
    bot: Any,
    message_to_edit: Optional[discord.Message],
    message: discord.Message,
    streamer: AsyncIterator,
    update_interval: float = _UPDATE_INTERVAL,
    raise_exception: bool = False,
    tools: Optional[List[Any]] = None,
    inactivity_timeout: float = 15.0,
    empty_fallback: bool = True,
    first_token_timeout: float = 0.0,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> str:
    """Consumes a token stream and updates Discord messages with time-based updates.
    
    This function processes tokens from the stream and updates Discord messages
    at regular intervals to avoid rate limiting. When the message grows beyond
    the Discord character limit, it creates a new continuation message.
    
    Args:
        bot: Discord bot instance.
        message_to_edit: Optional existing message to edit. If None, creates new.
        message: Original Discord message for context and channel information.
        streamer: Token stream iterator (async or sync).
        update_interval: Time interval (seconds) between message updates.
        raise_exception: If True, raise exception on failure instead of sending error message.
        tools: The tools the model was given (their written-out calls are hidden).
        inactivity_timeout: Max seconds to wait between tokens.
        empty_fallback: False makes an empty reply raise ``EmptyReplyError`` without posting
            anything, so the caller can ask again.
        first_token_timeout: Max seconds to wait for the first token; 0 means no separate limit.
        on_error: Called with the error when it is answered with the error message
            (``raise_exception`` False) instead of being raised.
        
    Returns:
        Full message result string.

    Raises:
        EmptyReplyError: The reply was empty and ``empty_fallback`` is False.
    """
    channel = message.channel
    
    # Get language converter for this server
    converter = None
    lang = 'zh_TW'  # Default language
    lang_manager = None
    
    if message and message.guild:
        lang_manager = bot.get_cog('LanguageManager')
        if lang_manager:
            guild_id = str(message.guild.id)
            lang = lang_manager.get_server_lang(guild_id)
            converter = get_converter(lang)
            _logger.info(f'Using language: {lang} for guild: {guild_id}')
    
    # Ensure there's an initial message to edit
    current_message = message_to_edit
    if current_message is None:
        processing_message = _get_processing_message(
            message,
            lang_manager,
            'processing'
        )
        current_message = await _safe_send_message(channel, processing_message)
    
    continuations: List[discord.Message] = []
    try:
        # Process token stream with time-based updates
        message_result, current_message = await _process_token_stream(
            streamer,
            converter,
            current_message,
            channel,
            message,
            lang_manager,
            update_interval,
            tools,
            inactivity_timeout,
            empty_fallback,
            first_token_timeout,
            continuations,
        )
        remember = getattr(bot, 'remember_continuations', None)
        if continuations and remember is not None:
            remember(message.id, continuations)

        return message_result

    except EmptyReplyError:
        raise
    except asyncio.CancelledError:
        # A timed out or replaced answer: whoever writes the next one starts at the first message.
        await _delete_messages(continuations)
        raise
    except Exception as exc:
        await _delete_messages(continuations)
        if raise_exception:
            raise exc
        if on_error is not None:
            on_error(exc)
            
        await func.report_error(exc, 'Error generating GPT response')
        _logger.error(f'Error generating GPT response: {exc}')
        
        error_message = '不知道該怎麼回覆你了...'  # Default error message
        
        try:
            if message_to_edit:
                try:
                    success = await safe_edit_message(message_to_edit, error_message)
                    if not success:
                        await _safe_send_message(channel, error_message)
                except discord.errors.NotFound:
                    await _safe_send_message(channel, error_message)
            else:
                await _safe_send_message(channel, error_message)
        except Exception as send_exc:
            _logger.error(f'Failed to send error message: {send_exc}')

        return error_message
