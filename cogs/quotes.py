"""Hall of fame (名言堂) and the "who said this?" game.

When a message in a public channel gets enough ⭐ from other members, the bot remembers it
and, if an admin chose a channel, posts it there. ``/quote random`` shows one again and
``/quote guess`` asks who said it. A server admin turns this on in ``/setup``.

Only the message's place is stored, never its text: it is fetched when shown, so an edited
quote shows its new text and a deleted one disappears. Only channels everyone can read are
used, members hidden with ``/leaderboard optout`` are left out, and the author or a moderator
can take a quote down with ``/quote remove``.
"""

from __future__ import annotations

import asyncio
import random
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from addons.logging import get_logger
from addons.confirm import ConfirmView, ask
from addons.settings import base_config
from addons.visibility import can_post, current_member, is_public
from function import func

from .community import COMMUNITY_DB_PATH
from .community_lib.limits import CommunityLimits
from .community_lib.store import CommunityStore, GuildSettings, Quote
from .community_lib.text import cut
from .language_manager import LanguageManager

STAR = "⭐"
QUOTE_CHARS = 1000
GUESS_CHARS = 500
# The game needs this many quotes, so that the answer is not simply the last one added.
MIN_GUESS_QUOTES = 3
GUESS_OPTIONS = 4
GUESS_SECONDS = 20
GUESS_POINTS = 100
# Pause between two rounds in one channel.
GUESS_COOLDOWN_SECONDS = 30
# Pause between two quotes the AI posts in one channel (/quote random has its own cooldown).
RANDOM_COOLDOWN_SECONDS = 10
# "Start a round?" questions from the AI that may wait in one server at once (one per member).
MAX_PENDING_GUESS_ASKS = 5
# Quotes tried before giving up, when some turn out to be deleted or no longer public.
LOAD_ATTEMPTS = 5
# How often hall posts that could not be deleted are tried again.
TAKE_DOWN_RETRY_SECONDS = 600
# What a Discord call raises when it is refused, or when the network drops.
_DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
_USER_OR_ROLE_MENTION = re.compile(r"<@[!&]?\d+>")


class GuessView(discord.ui.View):
    """One button per suspect; every member may answer once and nothing is shown until time is up."""

    def __init__(self, cog: "QuotesCog", guild_id: int, author_id: int, suspects: List[Any]) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.author_id = author_id
        self.answers: Dict[int, int] = {}
        for member in suspects:
            button = discord.ui.Button(label=member.display_name[:80] or "?", style=discord.ButtonStyle.secondary)
            button.callback = self._picker(member.id)
            self.add_item(button)

    def _picker(self, suspect_id: int):
        async def pick(interaction: discord.Interaction) -> None:
            user_id = interaction.user.id
            if user_id == self.author_id:
                key = "guess_author"
            elif user_id in self.answers:
                key = "guess_once"
            else:
                self.answers[user_id] = suspect_id
                key = "guess_recorded"
            await interaction.response.send_message(self.cog._t(self.guild_id, key), ephemeral=True)

        return pick

    def winners(self) -> List[int]:
        return [user_id for user_id, suspect in self.answers.items() if suspect == self.author_id]


class QuotesCog(commands.Cog):
    """Remembers well-loved messages and plays "who said this?" with them."""

    quote = app_commands.Group(name="quote", description="The server's hall of fame", guild_only=True)

    def __init__(
        self, bot: commands.Bot, store: Optional[CommunityStore] = None, limits: Optional[CommunityLimits] = None
    ) -> None:
        self.bot = bot
        self.store = store or CommunityStore(COMMUNITY_DB_PATH)
        self.limits = limits or CommunityLimits.from_config(getattr(base_config, "community", {}))
        self.lang_manager: Optional[LanguageManager] = None
        self.logger = get_logger(server_id="Bot", source="quotes")
        self._now = time.time
        self.guess_seconds: float = GUESS_SECONDS
        # One ⭐ is handled at a time per server, so a message is added (and posted) once.
        self._locks: Dict[int, asyncio.Lock] = {}
        self._playing: Set[int] = set()
        self._last_round: Dict[int, float] = {}
        self._last_random: Dict[int, float] = {}
        # Rounds the AI offered that wait for a member's button: (guild_id, member_id) -> view.
        self._guess_asks: Dict[Tuple[int, int], ConfirmView] = {}
        self._rounds: Set[asyncio.Task] = set()
        # Stops running rounds when the cog is unloaded.
        self._closing = asyncio.Event()
        self._retrying: Optional[asyncio.Task] = None

    async def cog_load(self) -> None:
        self.lang_manager = LanguageManager.get_instance(self.bot)
        self._retrying = asyncio.create_task(self._run_retries())

    async def cog_unload(self) -> None:
        self._closing.set()
        for view in list(self._guess_asks.values()):
            view.stop()
        if self._retrying is not None:
            self._retrying.cancel()
            self._retrying = None

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def _t(self, guild_id: Any, key: str, **kwargs: Any) -> str:
        if self.lang_manager is None:
            return key
        return self.lang_manager.translate(str(guild_id), "commands", "quotes", "responses", key, **kwargs)

    # ------------------------------------------------------------ reading
    async def _settings(self, guild_id: int) -> Optional[GuildSettings]:
        """The settings while the hall of fame is on; None when off or unreadable."""
        try:
            settings = await asyncio.to_thread(self.store.read_settings, guild_id)
        except sqlite3.Error:
            return None
        return settings if settings.quotes_enabled else None

    async def _hidden(self, guild_id: int) -> Optional[Set[int]]:
        """Opted-out members, or None when the list cannot be read (then nothing is shown)."""
        try:
            return await asyncio.to_thread(self.store.read_optouts, guild_id)
        except sqlite3.Error:
            return None

    async def _find(self, message_id: int) -> Optional[Quote]:
        try:
            return await asyncio.to_thread(self.store.read_quote, message_id)
        except sqlite3.Error:
            return None

    async def _fetch(self, guild: Any, quote: Quote) -> Any:
        """The quoted message as it is now, or None. A deleted message is forgotten."""
        channel = guild.get_channel_or_thread(quote.channel_id)
        if not is_public(channel):
            return None
        try:
            return await channel.fetch_message(quote.message_id)
        except discord.NotFound:
            await self._on_deleted(guild.id, [quote.message_id])
        except discord.HTTPException:
            self.logger.warning(f"quotes: could not read message {quote.message_id}", exc_info=True)
        return None

    # ------------------------------------------------------------ adding
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None or str(payload.emoji) != STAR:
            return
        if payload.member is not None and payload.member.bot:
            return
        try:
            async with self._lock(payload.guild_id):
                await self._consider(payload.guild_id, payload.channel_id, payload.message_id)
        except Exception as error:
            self.logger.error("quotes: handling a star failed", exc_info=True)
            await func.report_error(error, "quotes: handling a star")

    async def _consider(self, guild_id: int, channel_id: int, message_id: int) -> None:
        """Adds the message to the hall of fame once enough other people have starred it."""
        settings = await self._settings(guild_id)
        guild = self.bot.get_guild(guild_id)
        if settings is None or guild is None or channel_id == settings.quotes_channel_id:
            return
        channel = guild.get_channel_or_thread(channel_id)
        if not is_public(channel):
            return
        known = await self._find(message_id)
        # A quote that never reached the hall (posting failed) is posted with a later star.
        if known is not None and (known.removed or known.hall_message_id is not None or settings.quotes_channel_id is None):
            return
        try:
            message = await channel.fetch_message(message_id)
        except discord.HTTPException:
            return
        author = message.author
        if author.bot or message.webhook_id is not None or not (message.content or self._image(message)):
            return
        stars = next((reaction for reaction in message.reactions if str(reaction.emoji) == STAR), None)
        if stars is None or stars.count < settings.quotes_threshold:
            return
        fans = 0
        async for user in stars.users(limit=100):
            if not user.bot and user.id != author.id:
                fans += 1
        if fans < settings.quotes_threshold:
            return
        now = self._now()
        if known is None and self.store.count_quotes_since(guild_id, now - 86400) >= self.limits.quotes_max_per_day:
            return
        hidden = await self._hidden(guild_id)
        settings = await self._settings(guild_id)
        if hidden is None or author.id in hidden or settings is None or not is_public(channel):
            return
        if known is None and not self.store.add_quote(guild_id, message_id, channel_id, author.id, now):
            return
        await self._post_to_hall(guild, settings, message)

    async def _post_to_hall(self, guild: Any, settings: GuildSettings, message: Any) -> None:
        hall = guild.get_channel(settings.quotes_channel_id) if settings.quotes_channel_id else None
        if hall is None:
            return
        try:
            posted = await hall.send(embed=self.embed(guild.id, message), allowed_mentions=discord.AllowedMentions.none())
        except _DISCORD_ERRORS:
            self.logger.warning(f"quotes: could not post in channel {hall.id}", exc_info=True)
            return
        self.store.set_quote_hall(message.id, hall.id, posted.id)

    @staticmethod
    def _image(message: Any) -> Optional[str]:
        for attachment in message.attachments:
            if str(getattr(attachment, "content_type", "") or "").startswith("image/") and not attachment.is_spoiler():
                return attachment.url
        return None

    def embed(self, guild_id: int, message: Any) -> discord.Embed:
        text = cut(message.content, QUOTE_CHARS)
        embed = discord.Embed(description=text or None, colour=discord.Colour.gold(), timestamp=message.created_at)
        avatar = getattr(message.author, "display_avatar", None)
        embed.set_author(name=message.author.display_name[:256], icon_url=getattr(avatar, "url", None))
        embed.add_field(name="\u200b", value=f"[{self._t(guild_id, 'jump')}]({message.jump_url})", inline=False)
        image = self._image(message)
        if image:
            embed.set_image(url=image)
        return embed

    # ------------------------------------------------------------ keeping in step
    async def _delete_hall_post(self, guild: Any, quote: Quote) -> bool:
        """Deletes the quote's post in the hall; False when it may still be up."""
        if getattr(guild, "unavailable", False):
            return False  # its channels are not known during an outage
        hall = guild.get_channel(quote.hall_channel_id) if quote.hall_channel_id else None
        if hall is None or quote.hall_message_id is None:
            return True
        try:
            await hall.get_partial_message(quote.hall_message_id).delete()
        except discord.NotFound:
            pass
        except _DISCORD_ERRORS:
            self.logger.warning(f"quotes: could not delete hall post {quote.hall_message_id}", exc_info=True)
            return False
        return True

    async def _finish_take_down(self, guild: Any, quote: Quote) -> None:
        """Deletes the hall post of a quote already taken down; if that fails it is tried again later."""
        if await self._delete_hall_post(guild, quote):
            self.store.finish_take_down(quote.message_id)

    async def _retry_take_downs(self) -> None:
        try:
            quotes = await asyncio.to_thread(self.store.read_unfinished_take_downs)
        except sqlite3.Error:
            return
        for quote in quotes:
            guild = self.bot.get_guild(quote.guild_id)
            if guild is not None:
                await self._finish_take_down(guild, quote)

    async def _run_retries(self) -> None:
        # Before the bot is ready every hall channel would look deleted.
        await self.bot.wait_until_ready()
        while not self._closing.is_set():
            try:
                await self._retry_take_downs()
            except Exception as error:
                self.logger.error("quotes: retrying take-downs failed", exc_info=True)
                await func.report_error(error, "quotes: retrying take-downs")
            try:
                await asyncio.wait_for(self._closing.wait(), timeout=TAKE_DOWN_RETRY_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def _on_deleted(self, guild_id: Optional[int], message_ids: List[int]) -> None:
        guild = self.bot.get_guild(guild_id) if guild_id is not None else None
        if guild is None:
            return
        # Behind the lock: a quote being posted right now is only found once its hall post is known.
        async with self._lock(guild_id):
            try:
                quotes = await asyncio.to_thread(self.store.read_quotes_of_messages, guild_id, message_ids)
            except sqlite3.Error:
                return
            gone = [quote for quote in quotes if quote.message_id in message_ids]
            for quote in quotes:
                if quote in gone:
                    self.store.take_down_quote(quote.message_id, forget=True)
                else:
                    # A moderator deleted the hall post: the quote is taken down and stays down.
                    self.store.remove_quote(quote.message_id)
        for quote in gone:
            await self._finish_take_down(guild, quote)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self._on_deleted(payload.guild_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self._on_deleted(payload.guild_id, list(payload.message_ids))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id is None or "content" not in payload.data:
            return
        quote = await self._find(payload.message_id)
        guild = self.bot.get_guild(payload.guild_id)
        if quote is None or quote.removed or guild is None or quote.hall_message_id is None:
            return
        message = await self._fetch(guild, quote)
        hall = guild.get_channel(quote.hall_channel_id)
        if message is None or hall is None:
            return
        try:
            await hall.get_partial_message(quote.hall_message_id).edit(embed=self.embed(guild.id, message))
        except discord.HTTPException:
            self.logger.warning(f"quotes: could not update hall post {quote.hall_message_id}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_hidden(self, guild_id: int, user_id: int) -> None:
        """Takes down the quotes of a member who just opted out."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        async with self._lock(guild_id):
            try:
                quotes = await asyncio.to_thread(self.store.read_quotes, guild_id)
            except sqlite3.Error:
                return
            quotes = [quote for quote in quotes if quote.author_id == user_id]
            for quote in quotes:
                self.store.take_down_quote(quote.message_id, forget=True)
        for quote in quotes:
            await self._finish_take_down(guild, quote)

    # ------------------------------------------------------------ commands
    async def _pick(
        self, guild: Any, hidden: Set[int], quotes: List[Quote], text_only: bool = False
    ) -> Optional[Tuple[Quote, Any]]:
        candidates = [q for q in quotes if q.author_id not in hidden and guild.get_member(q.author_id) is not None]
        random.shuffle(candidates)
        for quote in candidates[:LOAD_ATTEMPTS]:
            message = await self._fetch(guild, quote)
            # The channel is checked again: it may have been made private while fetching.
            if message is None or not is_public(guild.get_channel_or_thread(quote.channel_id)):
                continue
            if message.content.strip() if text_only else True:
                return quote, message
        return None

    async def _open_quotes(self, guild_id: int) -> Tuple[Optional[str], Set[int], List[Quote]]:
        """``(problem, hidden members, quotes that may be shown)``; ``problem`` is a response key."""
        if await self._settings(guild_id) is None:
            return "off", set(), []
        hidden = await self._hidden(guild_id)
        if hidden is None:
            return "unavailable", set(), []
        quotes = [q for q in await asyncio.to_thread(self.store.read_quotes, guild_id) if q.author_id not in hidden]
        return None, hidden, quotes

    async def _random_embed(self, guild: Any) -> Tuple[Optional[str], Optional[discord.Embed]]:
        """A quote that may be shown now, or the response key saying why there is none."""
        problem, hidden, quotes = await self._open_quotes(guild.id)
        if problem is not None:
            return problem, None
        picked = await self._pick(guild, hidden, quotes)
        hidden_now = await self._hidden(guild.id)
        if picked is None or hidden_now is None or picked[0].author_id in hidden_now:
            return "empty", None
        return None, self.embed(guild.id, picked[1])

    @quote.command(name="random", description="Show a quote from the hall of fame")
    @app_commands.checks.cooldown(1, 10)
    async def random_quote(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        problem, embed = await self._random_embed(interaction.guild)
        if problem is not None:
            await interaction.followup.send(self._t(interaction.guild_id, problem))
            return
        await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def post_random(self, guild: Any, channel: Any) -> str:
        """Posts a random quote in ``channel`` for the AI's ``show_hall_of_fame_quote`` tool.

        Returns:
            "posted", or a response key: "off", "unavailable", "empty" or "busy".
        """
        now = self._now()
        if now - self._last_random.get(channel.id, float("-inf")) < RANDOM_COOLDOWN_SECONDS:
            return "busy"
        # Claimed before the first await, so calls made at once post one quote.
        self._last_random[channel.id] = now
        problem, embed = await self._random_embed(guild)
        if problem is not None:
            self._last_random.pop(channel.id, None)
            return problem
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        return "posted"

    def _round_busy(self, channel_id: int) -> bool:
        wait = GUESS_COOLDOWN_SECONDS - (self._now() - self._last_round.get(channel_id, float("-inf")))
        return channel_id in self._playing or wait > 0

    async def propose_guess(self, guild: Any, channel: Any, member: Any) -> str:
        """Asks ``member``, with buttons, whether to start "who said this?" (the AI's
        ``start_quote_guess`` tool): a round gives game points, so the model cannot start one itself.

        Returns:
            "asked", or a response key: "off", "unavailable", "too_few", "guess_busy" or "ask_limit".
        """
        problem, _, quotes = await self._open_quotes(guild.id)
        if problem is not None:
            return problem
        if len(quotes) < MIN_GUESS_QUOTES:
            return "too_few"
        if self._round_busy(channel.id):
            return "guess_busy"
        others = sum(1 for (server, user) in self._guess_asks if server == guild.id and user != member.id)
        if others >= MAX_PENDING_GUESS_ASKS:
            return "ask_limit"

        async def on_confirm() -> str:
            # Checked as things are when the button is pressed.
            presser = await current_member(guild, member.id)
            if presser is None or not can_post(channel, presser):
                return self._t(guild.id, "cannot_post")
            if self._closing.is_set():
                return self._t(guild.id, "unavailable")
            if self._round_busy(channel.id):
                return self._t(guild.id, "guess_busy")
            self._playing.add(channel.id)
            task = asyncio.create_task(self._offered_round(guild, channel))
            self._rounds.add(task)

            def done(finished: asyncio.Task) -> None:
                # Also frees the channel when the task was cancelled before it ran.
                self._rounds.discard(finished)
                self._playing.discard(channel.id)

            task.add_done_callback(done)
            return self._t(guild.id, "guess_started")

        view = ConfirmView(
            member.id, lambda key: self._t(guild.id, key), on_confirm, self._guess_asks, (guild.id, member.id)
        )
        await ask(channel, self._t(guild.id, "ask_guess", member=f"<@{member.id}>"), view)
        return "asked"

    async def _offered_round(self, guild: Any, channel: Any) -> None:
        async def send(content: Optional[str] = None, **kwargs: Any) -> Any:
            return await channel.send(content, **kwargs)

        try:
            await self._play(guild, channel, send)
        except Exception as error:
            self.logger.error("quotes: a round failed", exc_info=True)
            await func.report_error(error, "quotes: a round")

    def _suspects(self, guild: Any, author: Any, hidden: Set[int], quotes: List[Quote]) -> List[Any]:
        """The author and up to three others: other quoted members first, then anyone else."""
        def usable(member: Any) -> bool:
            return member is not None and not member.bot and member.id != author.id and member.id not in hidden

        quoted = [guild.get_member(user_id) for user_id in {q.author_id for q in quotes}]
        others = [member for member in quoted if usable(member)]
        random.shuffle(others)
        if len(others) < GUESS_OPTIONS - 1:
            rest = [m for m in guild.members if usable(m) and m not in others]
            others += random.sample(rest, min(len(rest), GUESS_OPTIONS - 1 - len(others)))
        suspects = [author, *others[: GUESS_OPTIONS - 1]]
        random.shuffle(suspects)
        return suspects

    @quote.command(name="guess", description="Play: who said this?")
    async def guess(self, interaction: discord.Interaction) -> None:
        guild, guild_id, channel_id = interaction.guild, interaction.guild_id, interaction.channel_id
        if self._round_busy(channel_id):
            await interaction.response.send_message(self._t(guild_id, "guess_busy"), ephemeral=True)
            return
        self._playing.add(channel_id)
        try:
            await interaction.response.defer(thinking=True)

            async def send(content: Optional[str] = None, **kwargs: Any) -> Any:
                if content is None:
                    return await interaction.followup.send(wait=True, **kwargs)
                return await interaction.followup.send(content, wait=True, **kwargs)

            await self._play(guild, interaction.channel, send)
        finally:
            self._playing.discard(channel_id)

    async def _play(self, guild: Any, channel: Any, send: Any) -> None:
        """One round in ``channel``; ``send`` posts its messages."""
        guild_id = guild.id
        problem, hidden, quotes = await self._open_quotes(guild_id)
        if problem is not None:
            await send(self._t(guild_id, problem))
            return
        if len(quotes) < MIN_GUESS_QUOTES:
            await send(self._t(guild_id, "too_few", count=MIN_GUESS_QUOTES))
            return
        picked = await self._pick(guild, hidden, quotes, text_only=True)
        author = guild.get_member(picked[0].author_id) if picked else None
        suspects = self._suspects(guild, author, hidden, quotes) if author else []
        if len(suspects) < 2:
            await send(self._t(guild_id, "empty"))
            return
        quote, message = picked
        self._last_round[channel.id] = self._now()
        # A mention in the text could give the author away (or name someone as a hint).
        text = cut(_USER_OR_ROLE_MENTION.sub("@…", message.content), GUESS_CHARS)
        embed = discord.Embed(
            title=self._t(guild_id, "guess_title"), description=f">>> {text}", colour=discord.Colour.blurple()
        )
        embed.set_footer(text=self._t(guild_id, "guess_footer", seconds=int(self.guess_seconds)))
        view = GuessView(self, guild_id, quote.author_id, suspects)
        quiet = discord.AllowedMentions.none()
        sent = await send(embed=embed, view=view, allowed_mentions=quiet)
        try:
            await asyncio.wait_for(self._closing.wait(), timeout=self.guess_seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            view.stop()
        if self._closing.is_set():
            return
        hidden = await self._hidden(guild_id)
        winners = view.winners()
        if winners:
            points = {user_id: GUESS_POINTS for user_id in winners}
            self.store.add_game_scores(guild_id, "who_said", points, self._now())
        # Fetched again: it may have been deleted or taken down while people were guessing.
        current = await self._find(quote.message_id)
        if hidden is None or quote.author_id in hidden or current is None or current.removed:
            result = discord.Embed(title=self._t(guild_id, "guess_title"), description=self._t(guild_id, "withdrawn"))
        else:
            result = self.embed(guild_id, message)
            shown = [user_id for user_id in winners if user_id not in hidden]
            names = " ".join(f"<@{user_id}>" for user_id in shown[:30])
            line = self._t(guild_id, "guess_winners", users=names) if shown else self._t(guild_id, "guess_nobody")
            result.title = self._t(guild_id, "guess_answer", name=author.display_name)[:256]
            result.add_field(name="\u200b", value=line[:1024], inline=False)
        try:
            await sent.edit(embed=result, view=None, allowed_mentions=quiet)
        except discord.HTTPException:
            self.logger.warning("quotes: could not reveal the answer", exc_info=True)
        if winners:
            self.bot.dispatch("game_scores_added", guild, channel, points, "who_said")

    @quote.command(name="remove", description="Take a message out of the hall of fame")
    @app_commands.describe(message="Link to the message (or to its hall of fame post)")
    async def remove(self, interaction: discord.Interaction, message: str) -> None:
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)
        ids = re.findall(r"\d{15,20}", message)
        quote = None
        if ids:
            try:
                async with self._lock(guild_id):
                    found = await asyncio.to_thread(self.store.read_quotes_of_messages, guild_id, [int(ids[-1])])
            except (sqlite3.Error, OverflowError):  # OverflowError: a number too large to be an id
                found = []
            quote = found[0] if found else None
        if quote is None:
            await interaction.followup.send(self._t(guild_id, "not_quoted"), ephemeral=True)
            return
        if interaction.user.id != quote.author_id:
            channel = interaction.guild.get_channel_or_thread(quote.channel_id)
            permissions = channel.permissions_for(interaction.user) if channel is not None else None
            if not getattr(permissions, "manage_messages", False):
                await interaction.followup.send(self._t(guild_id, "not_yours"), ephemeral=True)
                return
        self.store.take_down_quote(quote.message_id, forget=False)
        await self._finish_take_down(interaction.guild, quote)
        await interaction.followup.send(self._t(guild_id, "removed"), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(QuotesCog(bot))
