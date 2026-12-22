"""Where the reply agent gets the system context (stored memory, knowledge, time, player status).

The block changes with every message. In the system prompt it sat in front of the whole
conversation, so a model server's prompt cache (vLLM prefix caching) could not reuse anything
after it. It is now a note right before the message being answered: the system prompt and the
earlier conversation stay identical from one reply to the next, and the last thing the model
reads is still the user's message and the tool results.
"""

from __future__ import annotations

from typing import List, Sequence

from langchain_core.messages import BaseMessage, HumanMessage

_NOTE = (
    "[System context from your own memory and settings, not a message from any user. "
    "Use it where it helps; never answer or quote this note. Reply to the message that follows it.]"
)


def insert_reply_context(
    messages: Sequence[BaseMessage], system_context: str, history_length: int
) -> List[BaseMessage]:
    """Adds the system context note to the reply agent's messages.

    Args:
        messages: The conversation, oldest first and ending with the message being answered,
            followed by anything added for this reply (tool results).
        system_context: The system context block. May be empty.
        history_length: How many leading messages are the conversation.

    Returns:
        A new list with the note before the last conversation message (at the start when there
        is no conversation). ``messages`` is not modified.
    """
    result = list(messages)
    if system_context:
        position = max(min(history_length, len(result)) - 1, 0)
        result.insert(position, HumanMessage(content=f"{_NOTE}\n\n{system_context}"))
    return result
