"""Confirm and Cancel buttons that ask one member to approve a step the AI proposed for them.

The AI's tools never change a member's saved state on the model's word alone: they post one of
these, and the step runs only when that member presses Confirm themselves.
"""

from __future__ import annotations

import io
from typing import Any, Awaitable, Callable, Dict, Hashable, Optional, Union

import discord

from addons.logging import get_logger

_logger = get_logger(server_id="Bot", source="confirm")

# How long a member has to answer.
ASK_SECONDS = 180

# Longest quote of a text below a question of ``ask_member`` (Discord allows 2000 characters).
_DETAILS_CHARS = 1500

# Used by ``ask_member`` when the language manager is not loaded.
_MEMBER_FALLBACK = {
    "clear_memory": "{member}, this will permanently clear your personal memory (preferences, background, and personal word and emoji counts). Community records and activity counts will be kept. Continue?",
    "update_guild": "{member}, add this to the knowledge of the whole server?",
    "update_channel": "{member}, add this to the knowledge of this channel?",
    "clear_guild": "{member}, erase all the knowledge of the whole server? This cannot be undone.",
    "clear_channel": "{member}, erase all the knowledge of this channel? This cannot be undone.",
    "no_permission": "You are no longer allowed to do this; nothing changed.",
    "ask_confirm": "Confirm",
    "ask_cancel": "Cancel",
    "ask_not_yours": "Only the member being asked can answer.",
    "ask_done": "This question was already answered.",
    "ask_cancelled": "Cancelled; nothing changed.",
    "ask_expired": "No answer in time; nothing changed.",
    "ask_replaced": "Replaced by a newer request; nothing changed.",
}


class ConfirmView(discord.ui.View):
    """Runs ``on_confirm`` once, when ``owner_id`` presses Confirm.

    Args:
        owner_id: The only member who may press the buttons.
        text: Translates a key: "ask_confirm", "ask_cancel" (button labels), "ask_not_yours",
            "ask_done", "ask_cancelled", "ask_expired" and "ask_replaced".
        on_confirm: Does the step and returns what the message says afterwards.
        pending: Where the open question is kept under ``key``; a newer question for the same key
            replaces it (see ``ask``), and it is removed once answered.
    """

    def __init__(
        self,
        owner_id: int,
        text: Callable[[str], str],
        on_confirm: Callable[[], Awaitable[str]],
        pending: Optional[Dict[Hashable, "ConfirmView"]] = None,
        key: Hashable = None,
        timeout: float = ASK_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.text = text
        self.on_confirm = on_confirm
        self.pending = pending
        self.key = key
        self.message: Any = None
        # Edits that close the question pass this too: it takes down the file ``ask`` attached.
        self.closing: Dict[str, Any] = {}
        # Set before the first await of a press, so a second press can never run the step twice.
        self.done = False
        for item, label in zip(self.children, ("ask_confirm", "ask_cancel")):
            item.label = text(label)

    def _finish(self) -> bool:
        """Marks the question answered; False when it already was."""
        if self.done:
            return False
        self.done = True
        self.stop()
        if self.pending is not None and self.pending.get(self.key) is self:
            del self.pending[self.key]
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(self.text("ask_not_yours"), ephemeral=True)
            return False
        return True

    @discord.ui.button(emoji="✅", label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self._finish():
            await interaction.response.send_message(self.text("ask_done"), ephemeral=True)
            return
        # Acknowledged first: the step may wait for a lock longer than Discord's 3 seconds.
        await interaction.response.defer()
        content = await self.on_confirm()
        await interaction.edit_original_response(content=content, view=None, **self.closing)

    @discord.ui.button(emoji="✖️", label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self._finish():
            await interaction.response.send_message(self.text("ask_done"), ephemeral=True)
            return
        await interaction.response.edit_message(content=self.text("ask_cancelled"), view=None, **self.closing)

    async def _close(self, key: str) -> None:
        if not self._finish() or self.message is None:
            return
        await close_late(self.message, self.text(key), **self.closing)

    async def on_timeout(self) -> None:
        await self._close("ask_expired")

    async def replace(self) -> None:
        """Closes this question because a newer one for the same thing was asked."""
        await self._close("ask_replaced")


async def ask(
    channel: Any,
    content: Union[str, Callable[[], str]],
    view: ConfirmView,
    allowed_mentions: Optional[discord.AllowedMentions] = None,
    still_allowed: Optional[Callable[[], Awaitable[bool]]] = None,
    full_text: Optional[str] = None,
) -> Optional[ConfirmView]:
    """Posts ``view`` under ``content``, replacing the open question under its key.

    ``content`` may be a function, called only once the replaced question is closed, so the text
    reflects what may be shown at the moment it is posted. Nobody is pinged unless
    ``allowed_mentions`` names them.

    ``still_allowed`` is awaited after the replaced question is closed and before anything is posted,
    for a check that can go stale during that wait (such as the asked member opting out of being
    named). When it returns False nothing is posted, the key is released, and None is returned.

    ``full_text`` is attached as a text file while the question is open: for a text that ``content``
    only shows the start of, so nobody confirms something they could not read.
    """
    previous = None
    if view.pending is not None:
        previous = view.pending.get(view.key)
        view.pending[view.key] = view
    try:
        if previous is not None:
            await previous.replace()
        if still_allowed is not None and not await still_allowed():
            view._finish()
            return None
        text = content() if callable(content) else content
        extra: Dict[str, Any] = {}
        if full_text is not None:
            extra["file"] = discord.File(io.BytesIO(full_text.encode("utf-8")), filename="full_text.txt")
            view.closing = {"attachments": []}
        view.message = await channel.send(
            text, view=view, allowed_mentions=allowed_mentions or discord.AllowedMentions.none(), **extra
        )
    except BaseException:
        # Also when the task is cancelled, so the key is never left reserved.
        view._finish()
        raise
    if view.done:
        # A newer question replaced this one while it was being sent: its buttons would never work.
        await close_late(view.message, view.text("ask_replaced"), **view.closing)
    return view


def member_text(bot: Any, guild_id: str, key: str, **kwargs: Any) -> str:
    """A translated line of the questions ``ask_member`` posts."""
    language = bot.get_cog("LanguageManager") if bot is not None else None
    if language is not None:
        text = language.translate(guild_id, "commands", "userdata", "ai_confirm", key, **kwargs)
        if isinstance(text, str) and text:
            return text
    return _MEMBER_FALLBACK[key].format(**kwargs)


async def ask_member(
    bot: Any, message: Any, question: str, on_confirm: Callable[[], Awaitable[str]], details: str = ""
) -> None:
    """Asks the author of ``message`` to confirm ``question`` (a key of ``_MEMBER_FALLBACK``) in its channel.

    ``details`` is quoted below the question; a long one is also attached in full.
    """
    guild_id = str(message.guild.id) if getattr(message, "guild", None) is not None else "0"
    pending = getattr(bot, "member_asks", None)
    if not isinstance(pending, dict):
        pending = {}
        setattr(bot, "member_asks", pending)
    view = ConfirmView(
        message.author.id, lambda key: member_text(bot, guild_id, key), on_confirm, pending,
        (question, message.channel.id, message.author.id, details),
    )
    content = member_text(bot, guild_id, question, member=f"<@{message.author.id}>")
    extra: Dict[str, Any] = {}
    if details:
        quoted = "\n".join("> " + line for line in details.strip().splitlines())
        if len(quoted) > _DETAILS_CHARS:
            quoted = quoted[:_DETAILS_CHARS].rstrip() + "…"
            extra["full_text"] = details
        content = f"{content}\n{quoted}"
    await ask(message.channel, content, view, **extra)


async def close_late(message: Any, content: str, **closing: Any) -> None:
    """Turns a question whose buttons no longer do anything (expired, replaced, or answered before
    its message existed) into ``content``; ``closing`` fields go to the edit as well.

    Tried twice; if both edits fail the message is deleted, so dead buttons never stay up. A message
    that is already gone needs nothing.
    """
    for _ in range(2):
        try:
            await message.edit(content=content, view=None, **closing)
            return
        except discord.NotFound:
            return
        except discord.HTTPException:
            continue
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.HTTPException:
        _logger.warning("could not close or delete an old question", exc_info=True)
