"""Questions that expire or are replaced never keep buttons that do nothing (#384)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, List

import discord
import pytest

from addons.confirm import ConfirmView
from cogs.community import BirthdayProposalView
from cogs.events import EventDraft, EventDraftView


def _error(kind: type, status: int) -> discord.HTTPException:
    return kind(SimpleNamespace(status=status, reason="no"), "no")


class Message:
    """A message whose first ``failures`` edits fail with ``error``."""

    def __init__(self, failures: int, error: Exception, delete_error: Any = None) -> None:
        self.failures, self.error, self.delete_error = failures, error, delete_error
        self.calls: List[Any] = []

    async def edit(self, **kwargs: Any) -> None:
        if self.failures:
            self.failures -= 1
            self.calls.append("failed edit")
            raise self.error
        self.calls.append(kwargs)

    async def delete(self) -> None:
        self.calls.append("delete")
        if self.delete_error is not None:
            raise self.delete_error


def _confirm() -> ConfirmView:
    async def nothing() -> str:
        return ""

    return ConfirmView(1, lambda key: key, nothing)


def _draft() -> EventDraftView:
    cog: Any = SimpleNamespace(_t=lambda guild_id, key, **kwargs: key, _drafts={})
    return EventDraftView(cog, EventDraft(42, 500, 1, "raid", 0.0, 0, 15))


def _birthday() -> BirthdayProposalView:
    cog: Any = SimpleNamespace(_t=lambda guild_id, key, **kwargs: key, _birthday_proposals={})
    return BirthdayProposalView(cog, 42, 1, 2, 1, 1)


VIEWS = pytest.mark.parametrize("make, expired", [
    (_confirm, "ask_expired"), (_draft, "draft_expired"), (_birthday, "birthday_proposal_expired"),
])


@VIEWS
@pytest.mark.asyncio
async def test_a_timeout_whose_edit_fails_once_is_tried_again(make: Callable[[], Any], expired: str) -> None:
    view = make()
    view.message = Message(1, _error(discord.HTTPException, 500))
    await view.on_timeout()
    assert view.message.calls == ["failed edit", {"content": expired, "view": None}]


@VIEWS
@pytest.mark.asyncio
async def test_a_timeout_whose_edits_keep_failing_deletes_the_message(make: Callable[[], Any], expired: str) -> None:
    view = make()
    view.message = Message(9, _error(discord.HTTPException, 500), delete_error=_error(discord.Forbidden, 403))
    await view.on_timeout()  # even the delete failing is not an error for the caller
    assert view.message.calls == ["failed edit", "failed edit", "delete"]


@VIEWS
@pytest.mark.asyncio
async def test_a_message_that_is_already_gone_is_left_alone(make: Callable[[], Any], expired: str) -> None:
    view = make()
    view.message = Message(9, _error(discord.NotFound, 404))
    await view.on_timeout()
    assert view.message.calls == ["failed edit"]
