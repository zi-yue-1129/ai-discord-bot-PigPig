"""A reply made only of dots is never posted.

On 2026-12-05 17:27 UTC the live model wrote "..." and called ``dramatic_pause``. The reply
agent gets a single model call, so nothing followed and "..." stayed as the reply.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List

import pytest
from langchain_core.messages import AIMessageChunk

from llm.tools.interaction_tools import DiscordInteractionTools
from llm.utils import send_message as send_message_module
from llm.utils.send_message import EmptyReplyError

_MODEL = {"langgraph_node": "model"}
_CALL = {"name": "add_reaction", "args": '{"emoji": "x"}', "id": "c1", "index": 0}


class _Lang:
    """Language manager stand-in with a fixed empty-reply text."""

    def translate(self, *keys: str, **kwargs: Any) -> str:
        """Returns a marker for the empty-reply text."""
        return "EMPTY_FALLBACK" if "empty_fallback" in keys else "…"


def _process(chunks: List[AIMessageChunk], monkeypatch: pytest.MonkeyPatch, empty_fallback: bool) -> tuple:
    """Runs the stream processor and returns (result or raised error, edits, deletes)."""
    edits: List[str] = []
    deleted: List[bool] = []

    async def record_edit(message: Any, content: str, *args: Any, **kwargs: Any) -> bool:
        edits.append(content)
        return True

    async def delete() -> None:
        deleted.append(True)

    async def stream() -> Any:
        for chunk in chunks:
            yield chunk, _MODEL

    monkeypatch.setattr(send_message_module, "safe_edit_message", record_edit)
    try:
        outcome: Any = asyncio.run(
            send_message_module._process_token_stream(
                stream(),
                None,
                SimpleNamespace(delete=delete),
                SimpleNamespace(),
                SimpleNamespace(guild=SimpleNamespace(id=1)),
                _Lang(),
                update_interval=0,
                tools=[SimpleNamespace(name="add_reaction")],
                empty_fallback=empty_fallback,
            )
        )
    except EmptyReplyError as error:
        outcome = error
    return outcome, edits, deleted


@pytest.mark.parametrize("text", ["...", "<som>...<eom>", "<som> …… <eom>", "。。。"])
def test_a_dots_only_reply_without_a_tool_call_counts_as_empty(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, edits, _ = _process([AIMessageChunk(content=text)], monkeypatch, empty_fallback=False)

    assert isinstance(outcome, EmptyReplyError)
    assert edits == []


@pytest.mark.parametrize("text", ["...", "<som>...<eom>"])
def test_a_dots_only_reply_ends_in_the_fallback_when_no_retry_follows(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, edits, _ = _process([AIMessageChunk(content=text)], monkeypatch, empty_fallback=True)

    assert edits == ["EMPTY_FALLBACK"]
    assert outcome[0] == "EMPTY_FALLBACK"


@pytest.mark.parametrize("text", ["...", "<som>...<eom>"])
def test_dots_beside_a_tool_call_are_dropped_and_only_the_action_stays(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chunks = [AIMessageChunk(content=text), AIMessageChunk(content="", tool_call_chunks=[_CALL])]

    outcome, edits, deleted = _process(chunks, monkeypatch, empty_fallback=False)

    assert not isinstance(outcome, EmptyReplyError)
    assert edits == []
    assert deleted == [True]


def test_a_reply_that_only_starts_with_dots_is_posted_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [AIMessageChunk(content="<som>..."), AIMessageChunk(content="好吧<eom>")]

    _, edits, deleted = _process(chunks, monkeypatch, empty_fallback=False)

    assert edits == ["...好吧"]
    assert deleted == []


def test_the_reply_agent_has_no_pause_tool() -> None:
    names = [tool.name for tool in DiscordInteractionTools(SimpleNamespace()).get_tools()]

    assert "add_reaction" in names
    assert "dramatic_pause" not in names
