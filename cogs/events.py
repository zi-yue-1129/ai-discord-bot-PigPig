"""Events (揪團): a sign-up message with Join / Maybe / Leave buttons and a reminder before it starts.

``/event create`` posts the event with its time and the people going. With a limit, people who
join once it is full wait in line and move up when someone leaves. Shortly before the start
(``remind`` minutes, 15 by default) the bot mentions everyone going in the event's channel.
The buttons keep working after a restart (persistent view, looked up by the message).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Set, Tuple

import aiohttp
import dateparser
import discord
from discord import app_commands
from discord.ext import commands

from addons.logging import get_logger
from function import func

from addons.confirm import ConfirmView, ask, close_late
from addons.visibility import audience_can_read, can_post, can_read, current_member, is_public

from .community_lib.dates import configured_timezone
from .community_lib.store import CommunityStore
from .events_lib.store import CANCELLED, GOING, MAYBE, NATIVE_PENDING, NATIVE_REMOVED, OPEN, Event, EventStore, Roster
from .language_manager import LanguageManager

EVENTS_DB_PATH = "data/events.db"
MAX_TITLE_LENGTH = 100
MAX_CAPACITY = 100
MAX_REMIND_MINUTES = 24 * 60
MAX_HORIZON_SECONDS = 180 * 24 * 3600
MAX_UPCOMING_PER_USER = 5
MAX_UPCOMING_PER_GUILD = 25
MAX_DELIVERY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 60
# How long a press on a just-announced event waits for its creation to store the message.
CREATION_WAIT_SECONDS = 30
MAX_SLEEP_SECONDS = 30
# Embed field values are capped at 1024 characters; a mention is up to 22.
FIELD_LIMIT = 1024
MESSAGE_LIMIT = 2000
# How long the host has to confirm an event the AI proposed.
DRAFT_SECONDS = 180
# Events the AI proposed that may wait for confirmation at once in one server (one per member).
MAX_PENDING_DRAFTS_PER_GUILD = 5
COMMUNITY_DB_PATH = "data/community.db"
# An event can be moved this often; each move pings the people going.
RESCHEDULE_COOLDOWN_SECONDS = 600
# Moves that ping, per member per hour.
RESCHEDULE_NOTICES_PER_HOUR = 3
# How long an entry in Discord's event list lasts (events have no end time of their own).
NATIVE_DURATION = timedelta(hours=2)
# How often a cancelled event that could not be taken off that list is tried again.
NATIVE_RETRY_SECONDS = 600
NATIVE_REQUEST_TIMEOUT_SECONDS = 30
# What a Discord call raises when it is refused, or when the network drops.
_DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)


def mention_lines(user_ids: List[int], limit: int = FIELD_LIMIT, more: str = "+{count}") -> str:
    """Mentions joined by spaces, cut to fit ``limit`` with "+N" for the rest."""
    text = ""
    for index, user_id in enumerate(user_ids):
        piece = f"<@{user_id}>"
        rest = more.format(count=len(user_ids) - index)
        candidate = f"{text} {piece}".strip()
        # Room for the "+N" marker when more mentions follow.
        reserve = 0 if index == len(user_ids) - 1 else len(rest) + 1
        if len(candidate) + reserve > limit:
            return f"{text} {rest}".strip()
        text = candidate
    return text


def mention_groups(prefix: str, user_ids: List[int], limit: int = MESSAGE_LIMIT) -> List[List[int]]:
    """The people to mention in each message, so that ``prefix`` plus their mentions fits ``limit``."""
    groups: List[List[int]] = [[]]
    length = len(prefix)
    for user_id in user_ids:
        piece = len(f" <@{user_id}>")
        if groups[-1] and length + piece > limit:
            groups.append([])
            length = len(prefix)
        groups[-1].append(user_id)
        length += piece
    return groups


def mention_chunks(prefix: str, user_ids: List[int], limit: int = MESSAGE_LIMIT) -> List[str]:
    """``prefix`` followed by every mention, split into messages under ``limit`` characters."""
    return [prefix + "".join(f" <@{user_id}>" for user_id in users) for users in mention_groups(prefix, user_ids, limit)]


class EventView(discord.ui.View):
    """The buttons on every event message; the event is found by the message they are on."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    async def _answer(self, interaction: discord.Interaction, status: Optional[str]) -> None:
        # Looked up on each press, so messages posted before a reload reach the current cog.
        cog = self.bot.get_cog("EventsCog")
        if cog is not None:
            await cog.answer(interaction, status)

    @discord.ui.button(emoji="✅", label="Join", style=discord.ButtonStyle.success, custom_id="pigpig:event:join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._answer(interaction, GOING)

    @discord.ui.button(emoji="🤔", label="Maybe", style=discord.ButtonStyle.secondary, custom_id="pigpig:event:maybe")
    async def maybe(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._answer(interaction, MAYBE)

    @discord.ui.button(emoji="❌", label="Leave", style=discord.ButtonStyle.danger, custom_id="pigpig:event:leave")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._answer(interaction, None)


@dataclass
class EventDraft:
    """An event the AI proposed for a member; it is only made once they press Confirm."""

    guild_id: int
    channel_id: int
    creator_id: int
    title: str
    starts_at: float
    capacity: int
    remind_minutes: int


class EventDraftView(discord.ui.View):
    """Confirm and Cancel buttons under an event the AI proposed; only its host may press them."""

    def __init__(self, cog: "EventsCog", draft: EventDraft, timeout: float = DRAFT_SECONDS) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.draft = draft
        self.message: Any = None
        # Set before the first await of a press, so a second press can never make a second event.
        self.done = False
        for item, key in zip(self.children, ("draft_confirm", "draft_cancel")):
            item.label = cog._t(draft.guild_id, key)

    def finish(self) -> bool:
        """Marks the draft answered and frees its host's place; False when it already was."""
        if self.done:
            return False
        self.done = True
        self.stop()
        key = (self.draft.guild_id, self.draft.creator_id)
        if self.cog._drafts.get(key) is self:
            del self.cog._drafts[key]
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.draft.creator_id:
            await interaction.response.send_message(self.cog._t(self.draft.guild_id, "draft_not_yours"), ephemeral=True)
            return False
        return True

    @discord.ui.button(emoji="✅", label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.confirm_draft(interaction, self)

    @discord.ui.button(emoji="✖️", label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.finish():
            await interaction.response.send_message(self.cog._t(self.draft.guild_id, "draft_done"), ephemeral=True)
            return
        await interaction.response.edit_message(content=self.cog._t(self.draft.guild_id, "draft_cancelled"), view=None)

    async def close(self, key: str) -> None:
        """Ends the draft without making the event: "draft_expired" or "draft_replaced"."""
        if not self.finish() or self.message is None:
            return
        await close_late(self.message, self.cog._t(self.draft.guild_id, key))

    async def on_timeout(self) -> None:
        await self.close("draft_expired")


class EventsCog(commands.Cog):
    """Events people sign up for, with a reminder before they start."""

    event = app_commands.Group(name="event", description="Plan an event people can sign up for", guild_only=True)

    def __init__(
        self, bot: commands.Bot, store: Optional[EventStore] = None, community: Optional[CommunityStore] = None
    ) -> None:
        self.bot = bot
        self.store = store or EventStore(EVENTS_DB_PATH)
        self.community = community or CommunityStore(COMMUNITY_DB_PATH)
        # member -> when their recent moves pinged the people going.
        self._notice_times: Dict[Tuple[int, int], List[float]] = {}
        self.lang_manager: Optional[LanguageManager] = None
        self.logger = get_logger(server_id="Bot", source="events")
        self._now = time.time
        self._next_native_retry = 0.0
        self._wake: Optional[asyncio.Event] = None
        self._scheduler: Optional[asyncio.Task] = None
        self.view = EventView(bot)
        # One update at a time per event, so the message always shows the latest roster.
        self._locks: Dict[int, asyncio.Lock] = {}
        # Questions the AI posted that wait for a member's button: (guild_id, member_id) -> view.
        self._drafts: Dict[Tuple[int, int], EventDraftView] = {}
        self._answer_asks: Dict[Tuple[int, int], ConfirmView] = {}
        self._move_asks: Dict[Tuple[int, int], ConfirmView] = {}
        # Channels where an event is being created -> futures that finish when that creation ends.
        self._creations: Dict[Any, Set[asyncio.Future]] = {}
        self.hidden_ids: Callable[[int], Optional[Set[int]]] = self._read_hidden
        # Set on unload: a creation still waiting then makes no event nobody would look after.
        self._unloaded = False

    async def cog_load(self) -> None:
        self.lang_manager = LanguageManager.get_instance(self.bot)
        self.bot.add_view(self.view)
        self._wake = asyncio.Event()
        self._scheduler = asyncio.create_task(self._run_scheduler())

    async def cog_unload(self) -> None:
        self._unloaded = True
        self.view.stop()
        if self._scheduler is not None:
            self._scheduler.cancel()
            self._scheduler = None

    def _t(self, guild_id: Any, key: str, **kwargs: Any) -> str:
        if self.lang_manager is None:
            return key
        return self.lang_manager.translate(str(guild_id), "commands", "events", "responses", key, **kwargs)

    def _lock(self, event_id: int) -> asyncio.Lock:
        return self._locks.setdefault(event_id, asyncio.Lock())

    @contextlib.contextmanager
    def _creating(self, channel_id: Any) -> Iterator[None]:
        """Marks an event as being created in ``channel_id`` until the block ends.

        An announcement is live (buttons and all) before its event stores the message id, so a
        press in that gap finds no event. While the mark is set, such a press waits for the
        creation instead of treating the message as an orphan.

        Args:
            channel_id: The channel the event is announced in.

        Yields:
            Nothing; the mark is removed, and waiting presses released, when the block ends.
        """
        finished: asyncio.Future = asyncio.get_running_loop().create_future()
        self._creations.setdefault(channel_id, set()).add(finished)
        try:
            yield
        finally:
            running = self._creations[channel_id]
            running.discard(finished)
            if not running:
                del self._creations[channel_id]
            finished.set_result(None)

    async def _event_of_message_being_created(self, channel_id: Any, message_id: int) -> Optional[Event]:
        """Waits for the events being created in a channel, then looks up the event of a message.

        Args:
            channel_id: The channel of the pressed message.
            message_id: The pressed message.

        Returns:
            The event once its creation stored the message, or None when none owns it.
        """
        running = set(self._creations.get(channel_id, ()))
        if running:
            await asyncio.wait(running, timeout=CREATION_WAIT_SECONDS)
        return self.store.by_message(message_id)

    def _read_hidden(self, guild_id: int) -> Optional[Set[int]]:
        """Members hidden with /leaderboard optout, or None when the list cannot be read."""
        from llm.tools.user_stats import hidden_member_ids

        return hidden_member_ids(SimpleNamespace(bot=self.bot), guild_id)

    # ------------------------------------------------------------- rendering
    def render(self, event: Event, roster: Roster, hidden: Optional[Set[int]]) -> discord.Embed:
        """The event's public message. Members in ``hidden`` (everyone, when it is None) are neither
        named nor counted, the host included."""
        guild_id = event.guild_id

        def shown(user_ids: List[int]) -> List[int]:
            return [] if hidden is None else [user for user in user_ids if user not in hidden]

        roster = Roster(going=shown(roster.going), waiting=shown(roster.waiting), maybe=shown(roster.maybe))
        host = f"<@{event.creator_id}>" if shown([event.creator_id]) else self._t(guild_id, "hidden_host")
        cancelled = event.status == CANCELLED
        title = f"📅 {event.title}" if not cancelled else f"~~{event.title}~~ ({self._t(guild_id, 'cancelled_tag')})"
        when = f"<t:{int(event.starts_at)}:F> (<t:{int(event.starts_at)}:R>)"
        embed = discord.Embed(
            title=title[:256],
            description=self._t(guild_id, "embed_description", when=when, host=host),
            colour=discord.Colour.dark_grey() if cancelled else discord.Colour.blurple(),
        )
        more = self._t(guild_id, "and_more", count="{count}")
        going_name = self._t(guild_id, "going_field", count=len(roster.going))
        if event.capacity:
            going_name = self._t(guild_id, "going_field_limited", count=len(roster.going), limit=event.capacity)
        embed.add_field(name=going_name, value=mention_lines(roster.going, more=more) or "—", inline=False)
        if roster.waiting:
            embed.add_field(
                name=self._t(guild_id, "waiting_field", count=len(roster.waiting)),
                value=mention_lines(roster.waiting, more=more),
                inline=False,
            )
        if roster.maybe:
            embed.add_field(
                name=self._t(guild_id, "maybe_field", count=len(roster.maybe)),
                value=mention_lines(roster.maybe, more=more),
                inline=False,
            )
        embed.set_footer(text=self._t(guild_id, "embed_footer", id=event.id, minutes=event.remind_minutes))
        return embed

    def _localised_view(self, guild_id: Any) -> EventView:
        """A view with the same custom ids as the persistent one, labelled in the server's language."""
        view = EventView(self.bot)
        for item, key in zip(view.children, ("button_join", "button_maybe", "button_leave")):
            item.label = self._t(guild_id, key)
        return view

    async def _refresh_message(self, event: Event) -> None:
        """Shows the current roster on the event's message (when it still exists).

        While the opt-out list cannot be read an open event's message is left as it is.
        """
        channel = self.bot.get_channel(event.channel_id)
        if channel is None or event.message_id is None:
            return
        hidden = self.hidden_ids(event.guild_id)
        if hidden is None and event.status != CANCELLED:
            return
        view = None if event.status == CANCELLED else self._localised_view(event.guild_id)
        try:
            message = channel.get_partial_message(event.message_id)
            await message.edit(embed=self.render(event, self.store.roster(event), hidden), view=view)
        except discord.HTTPException:
            self.logger.warning(f"events: could not update the message of event {event.id}", exc_info=True)

    # ------------------------------------------------- Discord's event list
    def _sync_enabled(self, guild_id: int) -> bool:
        """Whether an admin turned the event list on; off when the settings cannot be read."""
        try:
            return self.community.read_settings(guild_id).event_sync_enabled
        except sqlite3.Error:
            return False

    async def sync_native(self, event_id: int) -> None:
        """Creates, updates or removes the event's entry in Discord's event list.

        The list is seen by the whole server, so only events announced in a public channel
        (see ``addons.visibility.is_public``) are listed, and only while the server has the
        option on. Nobody is named in the entry. Interrupted creations are reconciled
        before another Discord entry can be created.

        Args:
            event_id: Identifier of the announced event to synchronize.
        """
        async with self._lock(event_id):
            event = self.store.get(event_id)
            if event is None or event.message_id is None:
                return
            guild = self.bot.get_guild(event.guild_id) if hasattr(self.bot, "get_guild") else None
            if guild is None:
                return
            channel = guild.get_channel_or_thread(event.channel_id)
            wanted = (
                event.status != CANCELLED and event.starts_at > self._now()
                and self._sync_enabled(event.guild_id) and is_public(channel)
            )
            try:
                link = f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.message_id}"
                if event.discord_event_id == NATIVE_PENDING:
                    # The creation request may have succeeded before SQLite saved its ID.
                    # Recover the bot's entry by its unique announcement link.
                    entries = await asyncio.wait_for(
                        guild.fetch_scheduled_events(), timeout=NATIVE_REQUEST_TIMEOUT_SECONDS
                    )
                    entry = next(
                        (entry for entry in entries
                         if entry.creator_id == self.bot.user.id and entry.description
                         and entry.description.endswith(link)),
                        None,
                    )
                    recovered_id = entry.id if entry is not None else None
                    self.store.set_discord_event(event.id, recovered_id)
                    event = replace(event, discord_event_id=recovered_id)
                if not wanted:
                    await self._remove_native(guild, event)
                    return
                if event.discord_event_id == NATIVE_REMOVED:
                    return
                start = datetime.fromtimestamp(event.starts_at, timezone.utc)
                fields = dict(
                    name=event.title[:100],
                    start_time=start,
                    end_time=start + NATIVE_DURATION,
                    description=self._t(event.guild_id, "native_description", link=link)[:1000],
                    location=f"#{getattr(channel, 'name', '')}"[:100],
                )
                if event.discord_event_id is not None:
                    try:
                        entry = await guild.fetch_scheduled_event(event.discord_event_id)
                        await entry.edit(**fields)
                        return
                    except discord.NotFound:
                        self.store.set_discord_event(event.id, NATIVE_REMOVED)
                        return  # an admin removed it: leave it removed
                self.store.set_discord_event(event.id, NATIVE_PENDING)
                entry = await asyncio.wait_for(
                    guild.create_scheduled_event(
                        entity_type=discord.EntityType.external,
                        privacy_level=discord.PrivacyLevel.guild_only,
                        **fields,
                    ),
                    timeout=NATIVE_REQUEST_TIMEOUT_SECONDS,
                )
                self.store.set_discord_event(event.id, entry.id)
            except sqlite3.Error:
                # The announcement remains valid, and a pending creation can be recovered on the next sync.
                self.logger.error("events: could not save Discord event state for event %s", event.id, exc_info=True)
            except (*_DISCORD_ERRORS, ValueError):
                self.logger.warning(f"events: could not list event {event.id} in Discord's events", exc_info=True)

    async def _remove_native(self, guild: Any, event: Event) -> None:
        if event.discord_event_id in (None, NATIVE_REMOVED):
            return
        try:
            entry = await guild.fetch_scheduled_event(event.discord_event_id)
            await entry.delete()
        except discord.NotFound:
            pass
        self.store.set_discord_event(event.id, None)

    async def _retry_native_removals(self, now: float) -> None:
        """Takes cancelled events off Discord's event list when that failed at the time."""
        if now < self._next_native_retry:
            return
        self._next_native_retry = now + NATIVE_RETRY_SECONDS
        for event in self.store.cancelled_but_listed(now):
            await self.sync_native(event.id)

    # --------------------------------------------------------------- opt-out
    @commands.Cog.listener()
    async def on_member_hidden(self, guild_id: int, user_id: int) -> None:
        """Takes a member who just opted out off the messages of their upcoming events."""
        for event in self.store.upcoming(guild_id, self._now()):
            async with self._lock(event.id):
                event = self.store.get(event.id)
                if event is None:
                    continue
                roster = self.store.roster(event)
                if user_id != event.creator_id and user_id not in roster.going + roster.waiting + roster.maybe:
                    continue
                try:
                    await self._refresh_message(event)
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
                    self.logger.warning(f"events: could not update the message of event {event.id}", exc_info=True)

    # ----------------------------------------------------------- "go together"
    async def create_for_member(self, interaction: discord.Interaction, title: str, time_text: str) -> None:
        """Creates an event from a button or form (e.g. "go together" on a restaurant card),
        with the same limits as ``/event create``, when the member may post in the channel."""
        guild = interaction.guild
        member = await current_member(guild, interaction.user.id) if guild is not None else None
        if member is None or not can_post(interaction.channel, member):
            await interaction.response.send_message(self._t(interaction.guild_id, "cannot_post"), ephemeral=True)
            return
        title = " ".join(title.split())[:MAX_TITLE_LENGTH]
        with self._creating(interaction.channel_id):
            await self._create(interaction, title, time_text, 0, 15, must_post=True)

    # -------------------------------------------------------------- buttons
    async def answer(self, interaction: discord.Interaction, status: Optional[str]) -> None:
        """Records a button press: going, maybe, or leaving (``None``)."""
        message_id = interaction.message.id if interaction.message else None
        guild_id = interaction.guild_id
        # Acknowledge at once: waiting for the database or the lock (e.g. behind a reminder) must not
        # outlast Discord's 3 seconds.
        await interaction.response.defer()
        event = self.store.by_message(message_id) if message_id else None
        if event is None and message_id is not None:
            event = await self._event_of_message_being_created(interaction.channel_id, message_id)
        if event is None:
            await interaction.followup.send(self._t(guild_id, "event_gone"), ephemeral=True)
            # No event belongs to this message (e.g. an announcement that could not be taken back
            # when its creation failed): its buttons can never work, so the first press removes them.
            # Decided after the last await: an event whose creation is still running owns its message.
            if (
                message_id is not None
                and not self._creations.get(interaction.channel_id)
                and self.store.by_message(message_id) is None
            ):
                try:
                    await interaction.edit_original_response(view=None)
                except discord.HTTPException:
                    self.logger.warning(f"events: could not remove the buttons of message {message_id}", exc_info=True)
            return
        user_id = interaction.user.id

        async def show(event: Event, roster: Roster) -> None:
            hidden = self.hidden_ids(event.guild_id)
            if hidden is None:
                # The answer is saved; the message waits until the opt-out list can be read.
                return
            try:
                await interaction.edit_original_response(
                    embed=self.render(event, roster, hidden), view=self._localised_view(guild_id)
                )
            except discord.HTTPException:
                # The answer is saved either way; the confirmation and the promotion notice still go out.
                self.logger.warning(f"events: could not update the message of event {event.id}", exc_info=True)

        problem, event, before, after = await self._apply_answer(event.id, user_id, status, show)
        if problem is not None:
            await interaction.followup.send(self._t(guild_id, problem), ephemeral=True)
            return
        await interaction.followup.send(self._answer_text(guild_id, user_id, status, after), ephemeral=True)
        promoted = [user for user in after.going if user in before.waiting]
        if promoted:
            await self._announce_promotion(interaction.channel, event, promoted)

    async def _apply_answer(
        self, event_id: int, user_id: int, status: Optional[str], show: Callable[[Event, Roster], Awaitable[None]],
        allowed: Optional[Callable[[Event], Awaitable[bool]]] = None,
    ) -> Tuple[Optional[str], Optional[Event], Optional[Roster], Optional[Roster]]:
        """Records going, maybe or leaving (``None``) under the event's lock, and shows the new
        roster with ``show`` when it changed.

        Returns:
            ``(problem, event, roster before, roster after)``; ``problem`` is "event_gone" or
            "event_started" when nothing was recorded.
        """
        async with self._lock(event_id):
            # Checked under the lock: a cancel may have finished, or the start passed, while this one waited.
            event = self.store.get(event_id)
            if event is None or event.message_id is None or event.status == CANCELLED:
                return "event_gone", None, None, None
            if event.starts_at <= self._now():
                return "event_started", None, None, None
            if allowed is not None and not await allowed(event):
                return "not_found", None, None, None
            before = self.store.roster(event)
            if status is None:
                changed = self.store.leave(event.id, user_id)
            else:
                self.store.sign_up(event.id, user_id, status, self._now())
                changed = True
            after = self.store.roster(event)
            if changed:
                await show(event, after)
        return None, event, before, after

    async def answer_for_member(
        self, guild: discord.Guild, user_id: int, event_id: int, status: Optional[str]
    ) -> Tuple[Optional[str], Optional[Event], Optional[Roster]]:
        """Signs a member up (or out) of an event outside its buttons (the AI's ``join_event`` tool).

        The member must still be able to read the event's channel; an event they cannot read is
        "not_found", like for ``/event cancel``. Updates the event's message and tells anyone who
        moved up from the waiting list, in the event's channel.

        Returns:
            ``(problem, event, roster after)``; ``problem`` is a response key when nothing was recorded.
        """
        event = self.store.get(event_id)
        if event is None or event.message_id is None or event.guild_id != guild.id or event.status == CANCELLED:
            return "not_found", None, None
        channel = guild.get_channel_or_thread(event.channel_id)

        async def allowed(event: Event) -> bool:
            # Checked once the event's lock is held: access may have been taken away while this waited.
            member = await current_member(guild, user_id)
            return member is not None and can_read(guild.get_channel_or_thread(event.channel_id), member)

        async def show(event: Event, roster: Roster) -> None:
            await self._refresh_message(event)

        problem, event, before, after = await self._apply_answer(event.id, user_id, status, show, allowed)
        if problem is not None:
            return problem, None, None
        promoted = [user for user in after.going if user in before.waiting]
        if promoted:
            await self._announce_promotion(channel, event, promoted)
        return None, event, after

    async def propose_answer(self, channel: Any, member: Any, event_id: int, status: Optional[str]) -> Optional[str]:
        """Asks ``member`` in ``channel`` to confirm going, maybe or leaving (``None``) an event the AI
        found for them; ``answer_for_member`` runs only when they press Confirm.

        Returns:
            None once the question is posted, otherwise a response key ("not_found", "event_started").
        """
        guild = channel.guild
        event = self.store.get(event_id)
        if event is None or event.message_id is None or event.guild_id != guild.id or event.status == CANCELLED:
            return "not_found"
        if not can_read(guild.get_channel_or_thread(event.channel_id), member):
            return "not_found"
        if event.starts_at <= self._now():
            return "event_started"
        prompt_key = {GOING: "ask_going", MAYBE: "ask_maybe", None: "ask_leave"}[status]

        async def on_confirm() -> str:
            problem, event_now, roster = await self.answer_for_member(guild, member.id, event.id, status)
            if problem is not None:
                return self._t(guild.id, problem)
            if member.id in roster.waiting:
                # Not the place in line: it would tell how many (possibly hidden) members are ahead.
                return f"<@{member.id}> " + self._t(guild.id, "you_are_waiting_public")
            return f"<@{member.id}> " + self._answer_text(guild.id, member.id, status, roster)

        view = ConfirmView(
            member.id, lambda key: self._t(guild.id, key), on_confirm, self._answer_asks, (guild.id, member.id)
        )
        def prompt() -> str:
            # Worked out right before posting (after any replaced question was closed): the title is
            # only shown in the event's own channel, and only when everyone there may read its history
            # (it is in an older message); otherwise the event is named by number and link.
            title = self._shown_title(event, channel) if event.channel_id == channel.id else self._untitled(event)
            if title == event.title:
                title = f"**{title}**"
            return self._t(guild.id, prompt_key, member=f"<@{member.id}>", title=title)

        await ask(channel, prompt, view)
        return None

    def _answer_text(self, guild_id: Any, user_id: int, status: Optional[str], roster: Roster) -> str:
        if user_id in roster.going:
            return self._t(guild_id, "you_are_going")
        if user_id in roster.waiting:
            return self._t(guild_id, "you_are_waiting", position=roster.waiting.index(user_id) + 1)
        if user_id in roster.maybe:
            return self._t(guild_id, "you_are_maybe")
        return self._t(guild_id, "you_left")

    def _shown_title(self, event: Event, channel: Any) -> str:
        """The event's title for a new post in ``channel``, or a link to the event when some people
        who see the channel may not read its history (the title is in an older message)."""
        if audience_can_read(channel):
            return event.title
        return self._untitled(event)

    def _untitled(self, event: Event) -> str:
        """The event named by its number and a link, for places where its title may not show."""
        link = f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.message_id}"
        return self._t(event.guild_id, "untitled_event", id=event.id, link=link)

    async def _announce_promotion(self, channel: Any, event: Event, user_ids: List[int]) -> None:
        """Tells the people who moved up from the waiting list (and pings only them).

        Hidden members are left out (they still moved up), and nothing is posted while the opt-out
        list cannot be read.
        """
        hidden = self.hidden_ids(event.guild_id)
        if hidden is None:
            return
        user_ids = [user for user in user_ids if user not in hidden]
        if not user_ids:
            return
        text = self._t(event.guild_id, "promoted", title=self._shown_title(event, channel))
        try:
            for chunk in mention_chunks(text, user_ids):
                await channel.send(
                    chunk, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(u) for u in user_ids])
                )
        except discord.HTTPException:
            self.logger.warning(f"events: could not announce promotion for event {event.id}", exc_info=True)

    # ------------------------------------------------------------- commands
    def parse_time(self, text: str, guild_id: Any = None) -> Optional[datetime]:
        """The time ``text`` names, read like reminder times (``明天晚上8點``, ``30分鐘後``, ``tomorrow 8pm``)
        on the clock of the server ``guild_id``."""
        reminders = self.bot.get_cog("ReminderCog") if hasattr(self.bot, "get_cog") else None
        if reminders is not None and hasattr(reminders, "parse_time"):
            return reminders.parse_time(text, guild_id)
        zone = configured_timezone(self.bot, guild_id)
        now = datetime.fromtimestamp(self._now(), zone).replace(tzinfo=None)
        try:
            parsed = dateparser.parse(text, settings={"PREFER_DATES_FROM": "future", "RELATIVE_BASE": now})
        except (ValueError, OverflowError):
            return None
        if parsed is not None and parsed.tzinfo is None:
            return parsed.replace(tzinfo=zone)
        return parsed

    def check_start(self, guild_id: int, creator_id: int, starts_at: float) -> Optional[str]:
        """Why an event of ``creator_id`` starting at ``starts_at`` cannot be made now (a response
        key, see ``problem_text``), or None when it can."""
        now = self._now()
        if starts_at <= now:
            return "past_time"
        if starts_at - now > MAX_HORIZON_SECONDS:
            return "too_far"
        if self.store.count_upcoming(guild_id, now, creator_id) >= MAX_UPCOMING_PER_USER:
            return "user_limit"
        if self.store.count_upcoming(guild_id, now) >= MAX_UPCOMING_PER_GUILD:
            return "guild_limit"
        return None

    def problem_text(self, guild_id: Any, key: str) -> str:
        limits = {
            "user_limit": MAX_UPCOMING_PER_USER, "guild_limit": MAX_UPCOMING_PER_GUILD,
            "draft_limit": MAX_PENDING_DRAFTS_PER_GUILD,
        }
        return self._t(guild_id, key, limit=limits[key]) if key in limits else self._t(guild_id, key)

    # ------------------------------------------------------------- drafts
    async def post_draft(
        self, channel: Any, creator: Any, title: str, time_text: str, capacity: int = 0, remind_minutes: int = 15
    ) -> Tuple[Optional[str], Optional[EventDraft]]:
        """Posts an event the AI proposed, with a Confirm button only ``creator`` may press.

        Nothing is saved until they press it (see ``confirm_draft``).

        Returns:
            ``(None, draft)``, or ``(problem, None)`` with a response key: "invalid_title",
            "invalid_limit", "invalid_remind", "invalid_time" or one of ``check_start``'s.
        """
        guild_id = channel.guild.id
        title = " ".join(str(title or "").split())
        if not 1 <= len(title) <= MAX_TITLE_LENGTH:
            return "invalid_title", None
        if not 0 <= int(capacity) <= MAX_CAPACITY:
            return "invalid_limit", None
        if not 0 <= int(remind_minutes) <= MAX_REMIND_MINUTES:
            return "invalid_remind", None
        starts = self.parse_time(str(time_text or ""), guild_id)
        if starts is None:
            return "invalid_time", None
        draft = EventDraft(guild_id, channel.id, creator.id, title, starts.timestamp(), int(capacity), int(remind_minutes))
        problem = self.check_start(guild_id, creator.id, draft.starts_at)
        if problem is not None:
            return problem, None
        others = sum(1 for (guild, host) in self._drafts if guild == guild_id and host != creator.id)
        if others >= MAX_PENDING_DRAFTS_PER_GUILD:
            return "draft_limit", None
        # One draft per host: a new one (even the same event asked again) replaces the open one.
        key = (guild_id, creator.id)
        previous = self._drafts.get(key)
        view = EventDraftView(self, draft)
        self._drafts[key] = view
        try:
            # Inside the cleanup: a cancel while the old draft is edited must not leave this one reserved.
            if previous is not None:
                await previous.close("draft_replaced")
            view.message = await channel.send(self.draft_text(draft), view=view, allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            view.finish()
            raise
        if view.done:
            # Replaced while it was being sent: its buttons would never work.
            await close_late(view.message, self._t(guild_id, "draft_replaced"))
        return None, draft

    def draft_text(self, draft: EventDraft) -> str:
        when = f"<t:{int(draft.starts_at)}:F> (<t:{int(draft.starts_at)}:R>)"
        limit = str(draft.capacity) if draft.capacity else "∞"
        return self._t(
            draft.guild_id, "draft_prompt", host=f"<@{draft.creator_id}>", title=draft.title, when=when,
            limit=limit, minutes=draft.remind_minutes,
        )

    async def confirm_draft(self, interaction: discord.Interaction, view: EventDraftView) -> None:
        """Makes the drafted event and turns the draft message into the event's message."""
        with self._creating(interaction.channel_id):
            await self._confirm_draft(interaction, view)

    async def _confirm_draft(self, interaction: discord.Interaction, view: EventDraftView) -> None:
        """Does the work of ``confirm_draft`` while the channel is marked as having an event being created."""
        draft = view.draft
        if not view.finish():
            await interaction.response.send_message(self._t(draft.guild_id, "draft_done"), ephemeral=True)
            return
        # Acknowledged first: reading the opt-out list may outlast Discord's 3 seconds.
        await interaction.response.defer()
        try:
            event_id = await self._make_drafted_event(interaction, draft)
        except Exception:
            # The press was acknowledged, so Discord shows no error: the message has to say it.
            await close_late(interaction.message, self._t(draft.guild_id, "post_failed"), embed=None)
            raise
        if event_id is None:
            return
        if self._wake is not None:
            self._wake.set()
        await self.sync_native(event_id)

    async def _problem_after_waiting(
        self, interaction: discord.Interaction, creator_id: int, starts_at: float, must_post: bool
    ) -> Tuple[Optional[str], Optional[Set[int]]]:
        """Reads the opt-out list off the event loop, then decides whether the event may be made now.

        The list is read last and nothing is awaited after it, so the caller has to make and render
        the event without awaiting either: the limits then hold and the list is as fresh as it can be.

        Returns:
            ``(problem, hidden)``: a response key (see ``problem_text``) or None, and the hidden
            members (None when they cannot be read: ``render`` then names nobody).
        """
        member = await current_member(interaction.guild, creator_id) if must_post else None
        hidden = await asyncio.to_thread(self.hidden_ids, interaction.guild_id)
        if self._unloaded:
            return "post_failed", hidden
        if must_post and not can_post(interaction.channel, member):
            return "cannot_post", hidden
        return self.check_start(interaction.guild_id, creator_id, starts_at), hidden

    async def _make_drafted_event(self, interaction: discord.Interaction, draft: EventDraft) -> Optional[int]:
        """Saves the drafted event and shows it on the (already acknowledged) draft message.

        Returns:
            The event's id, or None when it may not be made now (the message then says why).
        """
        # The limits, the start and the host's access are checked again: time passed since the draft.
        problem, hidden = await self._problem_after_waiting(interaction, draft.creator_id, draft.starts_at, must_post=True)
        if problem is not None:
            await interaction.edit_original_response(content=self.problem_text(draft.guild_id, problem), view=None)
            return None
        now = self._now()
        event_id = self.store.add(
            draft.guild_id, draft.channel_id, draft.creator_id, draft.title, draft.starts_at, draft.capacity,
            draft.remind_minutes, now,
        )
        try:
            self.store.sign_up(event_id, draft.creator_id, GOING, now)
            event = self.store.get(event_id)
            await interaction.edit_original_response(
                content=None,
                embed=self.render(event, self.store.roster(event), hidden),
                view=self._localised_view(draft.guild_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except BaseException:
            # Also when the task is cancelled mid-edit. No event message (or no host on it): take the event back rather than leave one that
            # counts against the limits without buttons or a reminder.
            self.store.delete(event_id)
            raise
        try:
            self.store.set_message(event_id, interaction.message.id)
        except BaseException:
            # The posted buttons could not find the event: take it back (the caller says so on the message).
            self.store.delete(event_id)
            raise
        return event_id

    @event.command(name="create", description="Post an event people can join")
    @app_commands.describe(
        title="What the event is",
        time="When it starts (e.g. tomorrow 20:00, in 2 hours)",
        limit="Most people who can join; others wait in line (0 = no limit)",
        remind="Minutes before the start to remind everyone going (default 15)",
    )
    async def create(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, MAX_TITLE_LENGTH],
        time: str,
        limit: app_commands.Range[int, 0, MAX_CAPACITY] = 0,
        remind: app_commands.Range[int, 0, MAX_REMIND_MINUTES] = 15,
    ) -> None:
        with self._creating(interaction.channel_id):
            await self._create(interaction, title, time, limit, remind)

    async def _withdraw(self, interaction: discord.Interaction, text: str) -> None:
        """Takes back an acknowledged ``/event create``: its public message goes and ``text`` tells
        only the host why."""
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            # It could not be removed: at least it has no buttons, and it says so.
            try:
                await interaction.edit_original_response(content=text, embed=None, view=None)
            except discord.HTTPException:
                self.logger.warning(
                    f"events: a withdrawn announcement in channel {interaction.channel_id} could not be"
                    " removed; a moderator may delete it",
                    exc_info=True,
                )
        try:
            await interaction.followup.send(text, ephemeral=True)
        except discord.HTTPException:
            self.logger.warning("events: could not tell a host why their event was not made", exc_info=True)

    async def _create(
        self, interaction: discord.Interaction, title: str, time: str, limit: int, remind: int, must_post: bool = False
    ) -> None:
        """Does the work of ``/event create`` while the channel is marked as having an event being created.

        ``must_post`` checks again, right before the event is made, that the host may post in the channel.
        """
        guild_id = interaction.guild_id
        starts = self.parse_time(time, guild_id)
        if starts is None:
            await interaction.response.send_message(self._t(guild_id, "invalid_time"), ephemeral=True)
            return
        starts_at = starts.timestamp()
        problem = self.check_start(guild_id, interaction.user.id, starts_at)
        if problem is not None:
            await interaction.response.send_message(self.problem_text(guild_id, problem), ephemeral=True)
            return
        title = " ".join(title.split())
        # Acknowledged before the opt-out list is read, which may outlast Discord's 3 seconds. Thinking,
        # so that a button or form (see ``create_for_member``) gets a new message instead of its own edited.
        await interaction.response.defer(thinking=True)
        event_id: Optional[int] = None
        try:
            problem, hidden = await self._problem_after_waiting(interaction, interaction.user.id, starts_at, must_post)
            if problem is not None:
                await self._withdraw(interaction, self.problem_text(guild_id, problem))
                return
            now = self._now()
            event_id = self.store.add(
                guild_id, interaction.channel_id, interaction.user.id, title, starts_at, limit, remind, now
            )
            # The host is going to their own event.
            self.store.sign_up(event_id, interaction.user.id, GOING, now)
            event = self.store.get(event_id)
            message = await interaction.edit_original_response(
                embed=self.render(event, self.store.roster(event), hidden),
                view=self._localised_view(guild_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            # Without its message the event's buttons and reminder cannot work.
            self.store.set_message(event_id, message.id)
        except BaseException as error:
            # Also when the task was cancelled: no event stays behind that nobody can see or join.
            if event_id is not None:
                self.store.delete(event_id)
            if isinstance(error, Exception):
                # The command was acknowledged, so Discord shows no error by itself.
                await self._withdraw(interaction, self._t(guild_id, "post_failed"))
            if not isinstance(error, discord.HTTPException):
                raise
            self.logger.warning(f"events: could not post event {event_id}", exc_info=True)
            return
        if self._wake is not None:
            self._wake.set()
        await self.sync_native(event_id)

    @event.command(name="list", description="Show this server's upcoming events")
    async def list_events(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        # Events in channels the member cannot see stay hidden from them.
        events = [event for event in self.store.upcoming(guild_id, self._now()) if self._can_see(interaction, event)]
        if not events:
            await interaction.response.send_message(self._t(guild_id, "none_upcoming"), ephemeral=True)
            return
        # Hidden members are not counted, like on the event's message.
        hidden = self.hidden_ids(guild_id)
        lines = []
        for event in events:
            roster = self.store.roster(event)
            link = f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.message_id}"
            lines.append(
                self._t(
                    guild_id, "list_line" if hidden is not None else "list_line_uncounted", id=event.id,
                    title=event.title, when=f"<t:{int(event.starts_at)}:R>",
                    going=len([user for user in roster.going if user not in (hidden or ())]), link=link,
                )
            )
        text = "\n".join(lines)
        if len(text) > MESSAGE_LIMIT:
            text = text[: MESSAGE_LIMIT - 1] + "…"
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _event_channel(interaction: discord.Interaction, event: Event) -> Any:
        guild = interaction.guild
        return guild.get_channel_or_thread(event.channel_id) if guild is not None else None

    @classmethod
    def _can_see(cls, interaction: discord.Interaction, event: Event) -> bool:
        """Whether the interaction's member may read the event's channel (see ``addons.visibility``)."""
        return can_read(cls._event_channel(interaction, event), interaction.user)

    async def _may_cancel_now(self, interaction: discord.Interaction, event: Event) -> Optional[str]:
        """Checks the member as they are now (the interaction's member is a snapshot): None when they
        may still cancel, otherwise the reply. A member who cannot be found may not."""
        return await self._manage_refusal(interaction.guild, interaction.user.id, event)

    async def _manage_refusal(self, guild: Any, user_id: int, event: Event) -> Optional[str]:
        """``_may_cancel_now`` for a member given by id (the AI's buttons have no slash interaction)."""
        member = await current_member(guild, user_id)
        channel = guild.get_channel_or_thread(event.channel_id) if guild is not None else None
        if member is None or not can_read(channel, member):
            return "not_found"
        if event.creator_id != member.id:
            permissions = getattr(channel, "permissions_for", None)
            try:
                manages = bool(permissions and getattr(permissions(member), "manage_events", False))
            except (AttributeError, TypeError, discord.ClientException):
                manages = False
            if not manages:
                return "not_yours"
        return None

    @event.command(name="cancel", description="Cancel an event you created")
    @app_commands.describe(event_id="The event number (shown under the event)")
    async def cancel(self, interaction: discord.Interaction, event_id: int) -> None:
        guild_id = interaction.guild_id
        event = self.store.get(event_id)
        # An event in a channel the member cannot read is "not found", so its title never shows.
        if event is None or event.guild_id != guild_id or event.status == CANCELLED or not self._can_see(interaction, event):
            await interaction.response.send_message(self._t(guild_id, "not_found"), ephemeral=True)
            return
        permissions = getattr(interaction, "permissions", None)
        if event.creator_id != interaction.user.id and not getattr(permissions, "manage_events", False):
            await interaction.response.send_message(self._t(guild_id, "not_yours"), ephemeral=True)
            return
        # Acknowledge at once: waiting for the lock and the message edit must not outlast Discord's 3 seconds.
        await interaction.response.defer(ephemeral=True)
        async with self._lock(event.id):
            # Checked again before anything changes: another cancel may have run while this one
            # waited, and the member's access or roles may have changed.
            event = self.store.get(event.id)
            refusal = "not_found" if event is None else await self._may_cancel_now(interaction, event)
            if refusal is not None:
                await interaction.followup.send(self._t(guild_id, refusal), ephemeral=True)
                return
            if not self.store.cancel(event.id):
                await interaction.followup.send(self._t(guild_id, "already_cancelled"), ephemeral=True)
                return
            event = self.store.get(event.id)
            await self._refresh_message(event)
        await self.sync_native(event.id)
        # The edit took a while: the title is shown only if the member may still read the channel.
        member = await current_member(interaction.guild, interaction.user.id)
        title = event.title if can_read(self._event_channel(interaction, event), member) else self._untitled(event)
        await interaction.followup.send(self._t(guild_id, "cancelled", title=title), ephemeral=True)

    def _may_notify(self, guild_id: int, user_id: int) -> bool:
        """Counts one pinging notice against the member's hourly allowance; False when it is used up."""
        now = self._now()
        recent = [at for at in self._notice_times.get((guild_id, user_id), []) if now - at < 3600]
        allowed = len(recent) < RESCHEDULE_NOTICES_PER_HOUR
        if allowed:
            recent.append(now)
        self._notice_times[(guild_id, user_id)] = recent
        return allowed

    @event.command(name="reschedule", description="Move an event you created to another time")
    @app_commands.describe(event_id="The event number (shown under the event)", time="When it starts (e.g. tomorrow 20:00, in 2 hours)")
    async def reschedule(self, interaction: discord.Interaction, event_id: int, time: str) -> None:
        guild_id = interaction.guild_id
        event = self.store.get(event_id)
        if event is None or event.guild_id != guild_id or event.status == CANCELLED or not self._can_see(interaction, event):
            await interaction.response.send_message(self._t(guild_id, "not_found"), ephemeral=True)
            return
        permissions = getattr(interaction, "permissions", None)
        if event.creator_id != interaction.user.id and not getattr(permissions, "manage_events", False):
            await interaction.response.send_message(self._t(guild_id, "not_yours_move"), ephemeral=True)
            return
        starts = self.parse_time(time, guild_id)
        if starts is None:
            await interaction.response.send_message(self._t(guild_id, "invalid_time"), ephemeral=True)
            return
        starts_at = starts.timestamp()
        await interaction.response.defer(ephemeral=True)
        problem, event = await self._move(interaction.guild, interaction.user.id, event.id, starts_at)
        if problem is not None:
            await interaction.followup.send(self._t(guild_id, problem), ephemeral=True)
            return
        await interaction.followup.send(
            self._t(guild_id, "rescheduled", when=f"<t:{int(event.starts_at)}:F>"), ephemeral=True
        )

    def _move_refusal(self, event: Event, starts_at: float) -> Optional[str]:
        """Why ``event`` cannot be moved to ``starts_at`` now (a response key), or None."""
        now = self._now()
        if event.starts_at <= now:
            return "event_started"
        if starts_at <= now:
            return "past_time"
        if starts_at - now > MAX_HORIZON_SECONDS:
            return "too_far"
        if event.rescheduled_at is not None and now - event.rescheduled_at < RESCHEDULE_COOLDOWN_SECONDS:
            return "moved_recently"
        return None

    async def _move(
        self, guild: Any, user_id: int, event_id: int, starts_at: float
    ) -> Tuple[Optional[str], Optional[Event]]:
        """Moves an event for ``user_id`` (its host, or someone with Manage Events), updates its
        message and Discord's event list, and tells the others who are going.

        Returns:
            ``(None, moved event)``, or ``(response key, None)`` when nothing changed.
        """
        async with self._lock(event_id):
            # Checked under the lock: a cancel or another move may have run while this one waited.
            event = self.store.get(event_id)
            if event is None or event.guild_id != guild.id or event.status == CANCELLED:
                return "not_found", None
            refusal = await self._manage_refusal(guild, user_id, event)
            if refusal == "not_yours":
                refusal = "not_yours_move"
            refusal = refusal or self._move_refusal(event, starts_at)
            if refusal is not None:
                return refusal, None
            if not self.store.reschedule(event.id, starts_at, self._now()):
                return "not_found", None
            event = self.store.get(event.id)
            await self._refresh_message(event)
        if self._wake is not None:
            self._wake.set()
        await self.sync_native(event.id)
        await self._announce_move(guild, user_id, event)
        return None, event

    async def propose_reschedule(
        self, channel: Any, member: Any, event_id: int, time_text: str
    ) -> Tuple[Optional[str], Optional[float]]:
        """Asks ``member`` in ``channel`` to confirm moving an event (the AI's ``reschedule_event``
        tool); nothing changes until they press Confirm, and everything is checked again then.

        Returns:
            ``(None, new start)`` once the question is posted, otherwise ``(response key, None)``.
        """
        guild = channel.guild
        event = self.store.get(event_id)
        if event is None or event.guild_id != guild.id or event.status == CANCELLED:
            return "not_found", None
        refusal = await self._manage_refusal(guild, member.id, event)
        if refusal is not None:
            return "not_yours_move" if refusal == "not_yours" else refusal, None
        starts = self.parse_time(str(time_text or ""), guild.id)
        if starts is None:
            return "invalid_time", None
        starts_at = starts.timestamp()
        refusal = self._move_refusal(event, starts_at)
        if refusal is not None:
            return refusal, None
        key = (guild.id, member.id)
        others = sum(1 for (server, user) in self._move_asks if server == guild.id and user != member.id)
        if others >= MAX_PENDING_DRAFTS_PER_GUILD:
            return "draft_limit", None

        async def on_confirm() -> str:
            problem, moved = await self._move(guild, member.id, event.id, starts_at)
            if problem is not None:
                return self._t(guild.id, problem)
            return f"<@{member.id}> " + self._t(guild.id, "rescheduled", when=f"<t:{int(moved.starts_at)}:F>")

        view = ConfirmView(member.id, lambda k: self._t(guild.id, k), on_confirm, self._move_asks, key)

        def prompt() -> str:
            title = self._shown_title(event, channel) if event.channel_id == channel.id else self._untitled(event)
            if title == event.title:
                title = f"**{title}**"
            return self._t(
                guild.id, "ask_move", member=f"<@{member.id}>", title=title, when=f"<t:{int(starts_at)}:F>"
            )

        await ask(channel, prompt, view)
        return None, starts_at

    async def _announce_move(self, guild: Any, mover_id: int, event: Event) -> None:
        """Tells the others who are going, in the event's channel; hidden members are not pinged."""
        hidden = self.hidden_ids(event.guild_id)
        if hidden is None:
            return
        roster = self.store.roster(event)
        user_ids = [u for u in roster.going + roster.maybe if u not in hidden and u != mover_id]
        channel = guild.get_channel_or_thread(event.channel_id) if guild is not None else None
        if not user_ids or channel is None or not self._may_notify(event.guild_id, mover_id):
            return
        text = self._t(
            event.guild_id, "moved_notice", title=self._shown_title(event, channel), when=f"<t:{int(event.starts_at)}:F>"
        )
        try:
            for users in mention_groups(text, user_ids):
                mentions = discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(u) for u in users])
                await channel.send(mention_chunks(text, users)[0], allowed_mentions=mentions)
        except discord.HTTPException:
            self.logger.warning(f"events: could not announce the new time of event {event.id}", exc_info=True)

    # ------------------------------------------------------------- reminders
    async def _run_scheduler(self) -> None:
        """Sends due reminders, then sleeps until the next one or until an event is created."""
        # Before the bot is ready its channel cache is empty: every event would look like its channel was gone.
        await self.bot.wait_until_ready()
        while True:
            try:
                await self._deliver_due(self._now())
                await self._retry_native_removals(self._now())
                upcoming = self.store.next_reminder_at()
                delay = MAX_SLEEP_SECONDS if upcoming is None else min(max(0.0, upcoming - self._now()), MAX_SLEEP_SECONDS)
            except Exception as error:
                self.logger.error("Event reminder round failed", exc_info=True)
                await func.report_error(error, "event reminders")
                delay = RETRY_DELAY_SECONDS
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(delay, 0.5))
            except asyncio.TimeoutError:
                continue
            self._wake.clear()

    async def _deliver_due(self, now: float) -> None:
        for event in self.store.due_reminders(now):
            await self._remind(event, now)

    async def _remind(self, event: Event, now: float) -> None:
        """Reminds visible attendees; marks the event reminded once the messages were sent.

        Each message records whom it mentioned, so a retry after a failure (or a restart) mentions
        only the people still waiting for their reminder, even if someone left and joined again.
        """
        async with self._lock(event.id):
            # Read again under the lock: the event may have been cancelled since the due query.
            event = self.store.get(event.id)
            if event is None or event.status != OPEN:
                return
            reminded = set(self.store.reminded_users(event.id))
            going = [user for user in self.store.roster(event).going if user not in reminded]
            if not going or event.starts_at <= now - 3600:
                # Nobody (left) to remind, or the bot was off long past the start.
                self.store.mark_reminded(event.id)
                return
            channel = await self._resolve_channel(event, now)
            if channel is None:
                return
            key = "reminder" if event.starts_at > now else "reminder_now"
            when = f"<t:{int(event.starts_at)}:R>"
            # Whether the title may be shown is decided again for every message, since the channel's
            # permissions can change between them; the groups leave room for the longer of both texts.
            longest = max(
                (self._t(event.guild_id, key, title=title, when=when) for title in (event.title, self._shown_title(event, None))),
                key=len,
            )
            sent = False
            for users in mention_groups(longest, going):
                # Recheck before each send, including after awaiting an earlier chunk.
                try:
                    hidden = self.hidden_ids(event.guild_id)
                except Exception:
                    # The event can still be announced without identifying attendees.
                    self.logger.error("events: could not read reminder opt-outs", exc_info=True)
                    hidden = None
                if hidden is None:
                    self.logger.error("events: opt-outs unavailable for guild %s; suppressing reminder mentions", event.guild_id)
                users = [] if hidden is None else [user for user in users if user not in hidden]
                if not users and sent:
                    continue
                prefix = self._t(event.guild_id, key, title=self._shown_title(event, channel), when=when)
                mentions = discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(u) for u in users])
                # Recorded before sending and taken back on failure: a crash in between can at worst
                # miss these mentions, never repeat them.
                self.store.mark_users_reminded(event.id, users)
                try:
                    await channel.send(mention_chunks(prefix, users)[0], allowed_mentions=mentions)
                    sent = True
                except _DISCORD_ERRORS:
                    self.store.unmark_users_reminded(event.id, users)
                    self.logger.warning(f"events: reminder for event {event.id} failed", exc_info=True)
                    self._fail(event, now)
                    return
            self.store.mark_reminded(event.id)

    async def _resolve_channel(self, event: Event, now: float) -> Any:
        """The event's channel, fetched when it is not cached (e.g. an archived thread).

        Only a channel that no longer exists ends the reminder; other errors count as a failed attempt.
        """
        channel = self.bot.get_channel(event.channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(event.channel_id)
        except discord.NotFound:
            self.logger.info(f"events: channel of event {event.id} is gone; no reminder")
            self.store.mark_reminded(event.id)
        except _DISCORD_ERRORS:
            self.logger.warning(f"events: could not fetch the channel of event {event.id}", exc_info=True)
            self._fail(event, now)
        return None

    def _fail(self, event: Event, now: float) -> None:
        """Counts a failed reminder; after the last attempt the event is not tried again."""
        if self.store.record_failure(event.id, now + RETRY_DELAY_SECONDS) >= MAX_DELIVERY_ATTEMPTS:
            self.store.mark_reminded(event.id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventsCog(bot))
