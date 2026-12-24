"""Games: a quiz about the server's own history, a word chain, and guess the song.

Each quiz question is written by the model from one randomly picked memory, and the answer is
shown with where it came from (channel, day and a link to the original messages). In the word
chain, players continue each other's words and the bot steps in when nobody does. Guess the song
plays short clips of songs this server listened to (only ones everyone could hear). Points go to
the shared game leaderboard (``/leaderboard top kind:Game points``).
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from addons.logging import get_logger
from addons.settings import base_config
from addons.visibility import can_read, current_member
from function import func
from llm.game_writer import Charge, QuotaExhausted, write_chain_word

from .community import COMMUNITY_DB_PATH
from .community_lib.store import CommunityStore
from .games_lib.chain import (
    BOT_PLAYER,
    MAX_CJK_LENGTH,
    WordChain,
    homophones_available,
    last_char,
    normalise_word,
)
from .games_lib.discord_quiz import THREAD_TYPES, QuizAgainView, QuizGameMixin, StopView
from .games_lib.discord_quiz import QuizView as QuizView
from .games_lib.quiz import (
    ANSWER_SECONDS, MAX_MODEL_CALLS, MAX_QUIZ_ROUNDS, MAX_TOPIC_LENGTH, QuizLimits, QuizScoreboard, QuizSession, clean_topic,
)
from .games_lib import song_guess
from .language_manager import LanguageManager
from .music_lib.context import PlaybackContext

PAUSE_SECONDS = 4
# A word chain ends when nobody continues for this long; halfway through, the bot plays a word.
CHAIN_IDLE_SECONDS = 60
CHAIN_MAX_SECONDS = 15 * 60
# Reactions on word-like messages in a running chain.
CHAIN_REACTIONS = {None: "✅", "wrong_start": "❌", "used": "🔁", "dead_end": "🚫", "twice": "⏳"}
# Songs considered for guess the song (the server's most played ones).
SONG_POOL_SIZE = 200
# How long the Start button on a game the AI offered can be pressed, and how many offers a server may have open.
GAME_OFFER_SECONDS = 120
MAX_GAME_OFFERS = 3
GAMES = ("quiz", "chain", "guess_song")
MIN_SONGS = 3
MAX_OTHER_ROUNDS = 10
_LANGUAGE_NAMES = {"zh_TW": "Traditional Chinese", "zh_CN": "Simplified Chinese", "ja_JP": "Japanese", "en_US": "English"}


class GameOfferView(discord.ui.View):
    """Start and Cancel buttons on a game the AI offered; only the member it was offered to can press them.

    Nothing starts before Start is pressed, so text that tricks the model can at most post an offer.
    """

    def __init__(self, cog: "GamesCog", guild: Any, channel: Any, host: Any, game: str, options: Dict[str, Any]) -> None:
        super().__init__(timeout=GAME_OFFER_SECONDS)
        self.cog = cog
        self.guild = guild
        self.channel = channel
        self.host = host
        self.game = game
        self.options = options
        self.message: Any = None
        self.done = False
        start = discord.ui.Button(label=cog._t(guild.id, "offer_start"), style=discord.ButtonStyle.success)
        start.callback = self._start
        cancel = discord.ui.Button(label=cog._t(guild.id, "offer_cancel"), style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel
        self.add_item(start)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.host.id:
            await interaction.response.send_message(self.cog._t(self.guild.id, "offer_not_yours"), ephemeral=True)
            return False
        if self.done:
            await interaction.response.send_message(self.cog._t(self.guild.id, "offer_expired"), ephemeral=True)
            return False
        return True

    def close(self) -> None:
        """Ends the offer (once): its buttons stop working and the server may hold another one."""
        self.done = True
        self.stop()
        self.cog._forget_offer(self)

    async def _start(self, interaction: discord.Interaction) -> None:
        self.close()
        # Acknowledged first: looking the host up again may need a request to Discord.
        await interaction.response.defer()
        # The checks run again now, on the host as they are now: their permissions, the channel,
        # their voice channel or the music may have changed since the offer.
        host = await current_member(self.guild, self.host.id)
        if host is None or not self.cog.host_may_play(self.channel, host):
            text = self.cog._t(self.guild.id, "offer_denied")
        else:
            problem = await self.cog.start_game(self.game, self.guild, self.channel, host, **self.options)
            text = problem if problem is not None else self.cog._t(
                self.guild.id, "offer_started", user=host.mention, game=self.cog._t(self.guild.id, f"game_{self.game}")
            )
        try:
            await interaction.edit_original_response(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            # The bot may have lost access to edit the channel message since the offer was posted.
            self.cog.logger.exception("Could not edit the game offer", exc_info=True)
            try:
                await interaction.followup.send(text[:2000], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                # The offer is already closed even if Discord cannot deliver this notice.
                self.cog.logger.exception("Could not send the game offer result", exc_info=True)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.close()
        await interaction.response.edit_message(content=self.cog._t(self.guild.id, "offer_cancelled"), view=None)

    async def expire(self) -> None:
        """Takes the buttons off an offer nobody answered (or one a newer offer replaced)."""
        if self.done:
            return
        self.close()
        if self.message is not None:
            try:
                await self.message.edit(content=self.cog._t(self.guild.id, "offer_expired"), view=None)
            except discord.HTTPException:
                # The offer is already closed even if its message cannot be edited.
                self.cog.logger.exception("Could not remove the expired game offer", exc_info=True)

    async def on_timeout(self) -> None:
        await self.expire()


class GamesCog(QuizGameMixin, commands.Cog):
    """Server games; one game per channel at a time."""

    game = app_commands.Group(name="game", description="Play a game with the server", guild_only=True)

    def __init__(self, bot: commands.Bot, store: Optional[CommunityStore] = None) -> None:
        self.bot = bot
        self.store = store or CommunityStore(COMMUNITY_DB_PATH)
        self.lang_manager: Optional[LanguageManager] = None
        self.logger = get_logger(server_id="Bot", source="games")
        self._now = time.time
        self.answer_seconds: float = ANSWER_SECONDS
        self.pause_seconds: float = PAUSE_SECONDS
        community = getattr(base_config, "community", None) or {}
        self.quiz_limits = QuizLimits.from_config(community.get("quiz") if hasattr(community, "get") else None)
        self.chain_idle_seconds: float = CHAIN_IDLE_SECONDS
        self.chain_max_seconds: float = CHAIN_MAX_SECONDS
        # Kept on the bot, so a reloaded cog still sees the games and model calls of the old one.
        self.limits: GameLimits = getattr(bot, "game_limits", None) or GameLimits()
        bot.game_limits = self.limits
        self._tasks: Set[asyncio.Task] = set()
        # The running game of each channel (and of its thread): not only quizzes, every game has a session.
        self._quizzes: Dict[int, QuizSession] = {}
        self._quiz_replays: Set[QuizAgainView] = set()
        self._chains: Dict[int, "ChainGame"] = {}
        self._guesses: Dict[int, "GuessRound"] = {}
        self.clip_seconds: float = song_guess.CLIP_SECONDS
        self.guess_seconds: float = song_guess.GUESS_SECONDS
        # Open offers from the AI's start_server_game tool, by host.
        self._offers: Dict[int, GameOfferView] = {}
        # Set on unload: a Start press still waiting on Discord must not start a game afterwards.
        self._unloaded = False

    async def cog_load(self) -> None:
        self.lang_manager = LanguageManager.get_instance(self.bot)

    async def cog_unload(self) -> None:
        """Cancel games and wait for active quizzes to free their feeds and channels."""
        self._unloaded = True
        current = _current_task()
        quiz_tasks = {
            session.task for session in self._quizzes.values()
            if session.task is not None and session.task is not current
        }
        # A running game would keep posting (and playing) with nobody left to answer it.
        for task in list(self._tasks):
            task.cancel()
        for offer in list(self._offers.values()):
            offer.close()
        for replay in list(self._quiz_replays):
            replay.close()
        if quiz_tasks:
            await asyncio.wait(quiz_tasks)

    def _t(self, guild_id: Any, key: str, **kwargs: Any) -> str:
        if self.lang_manager is None:
            return key
        return self.lang_manager.translate(str(guild_id), "commands", "games", "responses", key, **kwargs)

    def _memory_store(self) -> Any:
        manager = getattr(self.bot, "vector_manager", None)
        store = getattr(manager, "store", None)
        return store if hasattr(store, "sample_memories") else None

    def record_scores(self, guild: Any, channel: Any, game: str, points: Dict[int, int], public: bool = True) -> None:
        """Saves a finished game's points and lets achievements react to them."""
        self.store.add_game_scores(guild.id, game, points, self._now(), public=public)
        dispatch = getattr(self.bot, "dispatch", None)
        if dispatch is not None and points:
            dispatch("game_scores_added", guild, channel, dict(points), game)

    # ------------------------------------------------------------ running games
    def _busy(self, interaction: discord.Interaction) -> Optional[str]:
        """Why a game cannot start here (the text to tell the host), or None.

        The host's chat quota is not touched here: each model call the game makes is charged instead.
        """
        return self._busy_at(interaction.guild_id, interaction.channel, interaction.user.id)

    def _busy_at(self, guild_id: int, channel: Any, host_id: int) -> Optional[str]:
        """``_busy`` for a host and channel given directly (the AI's ``start_server_game`` tool)."""
        if channel.id in self.limits.running:
            return self._t(guild_id, "busy")
        if host_id in self.limits.hosts:
            return self._t(guild_id, "hosting")
        music = self.bot.get_cog("YTMusic") if hasattr(self.bot, "get_cog") else None
        requests = getattr(music, "requests", None)
        if requests is not None and requests.is_request_channel(channel):
            # Every message there is taken as a song request, so no answer would reach the game.
            return self._t(guild_id, "request_channel")
        return None

    def _charge(self, host_id: Optional[int], guild_id: int) -> Optional[Charge]:
        """Charges each model attempt (fallback models included) to the host's chat quota and the server's."""
        limiter = getattr(self.bot, "rate_limiter", None)
        if limiter is None or host_id is None:
            return None
        return lambda: limiter.hit("chat", host_id, guild_id)

    def _quota_text(self, guild_id: int, error: QuotaExhausted) -> str:
        return self._t(guild_id, "rate_limited", seconds=max(1, round(error.retry_after)))

    def _claim(self, interaction: discord.Interaction) -> None:
        self._claim_at(interaction.channel.id, interaction.user.id)
        task = _current_task()
        if task is not None:
            self._tasks.add(task)

    def _claim_at(self, channel_id: int, host_id: int) -> None:
        self.limits.running.add(channel_id)
        self.limits.hosts.add(host_id)

    def _release(self, interaction: discord.Interaction) -> None:
        self._release_at(interaction.channel.id, interaction.user.id)

    def _release_at(self, channel_id: int, host_id: int) -> None:
        """Frees the channel and the host; also forgets the game's task (the one running this)."""
        self.limits.running.discard(channel_id)
        self.limits.hosts.discard(host_id)
        self._tasks.discard(_current_task())

    async def _start_problem(self, game: str, guild: Any, channel: Any, host: Any) -> Tuple[Optional[str], list]:
        """Why ``game`` cannot start (the text to tell the host), or None, and the song pool for guess the song.

        Nothing is awaited after the last check, so a caller may claim the channel right after.
        """
        if game == "guess_song":
            return await self._song_problem(guild, channel, host)
        problem = self._busy_at(guild.id, channel, host.id)
        if problem is None:
            problem = self._game_permission_problem(guild, channel, game)
        if problem is None and game == "quiz":
            if self._memory_store() is None or getattr(self.bot, "orchestrator", None) is None:
                problem = self._t(guild.id, "unavailable")
        return problem, []

    @staticmethod
    def host_may_play(channel: Any, host: Any) -> bool:
        """Whether ``host`` may start a game in ``channel`` themselves: read it, post in it and use commands there.

        In a private thread they must be in it (``can_read``); a locked or archived thread only
        takes games from someone who can manage threads.
        """
        try:
            permissions = channel.permissions_for(host)
        except Exception:
            # A host whose permissions are unknown cannot start the game.
            get_logger(server_id="Bot", source="games").exception("Could not check game host permissions", exc_info=True)
            return False
        if not can_read(channel, host):
            return False
        in_thread = getattr(channel, "type", None) in THREAD_TYPES
        if in_thread and (getattr(channel, "locked", False) or getattr(channel, "archived", False)):
            if not getattr(permissions, "manage_threads", False):
                return False
        send = "send_messages_in_threads" if in_thread else "send_messages"
        return all(getattr(permissions, name, False) for name in ("view_channel", send, "use_application_commands"))

    def quiz_subject_problem(self, guild: Any, member_id: Optional[int]) -> Optional[str]:
        """Why a quiz cannot be about ``member_id`` (a hidden member, a bot or a stranger all get the same answer), or None."""
        if member_id is None:
            return None
        member = guild.get_member(int(member_id))
        hidden = self._hidden_ids(guild)
        if member is None or getattr(member, "bot", False) or hidden is None or member.id in hidden:
            return self._t(guild.id, "topic_member_unavailable")
        return None

    def _forget_offer(self, offer: GameOfferView) -> None:
        if self._offers.get(offer.host.id) is offer:
            del self._offers[offer.host.id]

    async def offer_game(
        self, game: str, guild: Any, channel: Any, host: Any, rounds: int = 5, *, homophones: bool = False,
        days: Optional[int] = None, this_channel: bool = False, topic: str = "", member_id: Optional[int] = None,
    ) -> Optional[str]:
        """Posts a game offer with Start and Cancel buttons for ``host`` (the AI's ``start_server_game`` tool).

        Nothing starts until the host presses Start; the same checks as the slash commands run
        now (to answer at once) and again on the press. A host has one open offer (a new one
        replaces it) and a server at most ``MAX_GAME_OFFERS``.

        Returns:
            None once the offer is posted, otherwise the text telling the host why not.
        """
        if game not in GAMES:
            raise ValueError(f"unknown game {game!r}")
        options: Dict[str, Any] = {"rounds": _clamp_rounds(game, rounds)}
        if game == "chain":
            options = {"homophones": bool(homophones)}
        elif game == "quiz":
            options.update(days=max(1, min(int(days), 3650)) if days else None, this_channel=bool(this_channel))
            options.update(topic=clean_topic(topic), member_id=member_id)
            subject_problem = self.quiz_subject_problem(guild, member_id)
            if subject_problem is not None:
                return subject_problem
        if not self.host_may_play(channel, host):
            return self._t(guild.id, "offer_denied")
        problem, _ = await self._start_problem(game, guild, channel, host)
        if problem is not None:
            return problem
        if self._unloaded:
            return self._t(guild.id, "unavailable")
        previous = self._offers.get(host.id)
        others = [offer for offer in self._offers.values() if offer.guild.id == guild.id and offer is not previous]
        if len(others) >= MAX_GAME_OFFERS:
            return self._t(guild.id, "offer_limit")
        # Registered before the old offer is taken down (an await), so two quick requests leave one offer.
        offer = GameOfferView(self, guild, channel, host, game, options)
        self._offers[host.id] = offer
        text = self._t(
            guild.id, "offer", user=host.mention, game=self._t(guild.id, f"game_{game}"),
            seconds=int(GAME_OFFER_SECONDS),
        )
        try:
            if previous is not None:
                await previous.expire()
            offer.message = await channel.send(text, view=offer, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            offer.close()
            self.logger.exception("Could not post the game offer", exc_info=True)
            return self._t(guild.id, "failed")
        except BaseException:
            # Cancelled (or anything else): an offer with no message would hold a place until unload.
            offer.close()
            raise
        return None

    async def start_game(
        self, game: str, guild: Any, channel: Any, host: Any, rounds: int = 5, *, homophones: bool = False,
        days: Optional[int] = None, this_channel: bool = False, play_in: Any = None, topic: str = "",
        member_id: Optional[int] = None,
    ) -> Optional[str]:
        """Starts a game hosted by ``host`` in ``channel`` in the background (Start on an offer of the AI).

        ``play_in`` is the thread an earlier game was played in (a replay): the game continues there
        when it can, and opens a new thread (with a note) when not. ``channel`` still decides the
        permissions, the claims and which memories may be shown.

        The same checks as the slash commands apply; the game's first message is posted in the
        channel without pinging anyone, and the host is charged for its model calls as usual.

        Returns:
            None once it started, otherwise the text telling the host why not.
        """
        if game not in GAMES:
            raise ValueError(f"unknown game {game!r}")
        rounds = _clamp_rounds(game, rounds)
        problem, pool = await self._start_problem(game, guild, channel, host)
        if problem is None and self._unloaded:
            problem = self._t(guild.id, "unavailable")
        if problem is None and game == "quiz":
            problem = self.quiz_subject_problem(guild, member_id)
        # Checked again after the reads above: the host's permissions may have changed meanwhile.
        if problem is None and not self.host_may_play(channel, host):
            problem = self._t(guild.id, "offer_denied")
        if problem is not None:
            return problem

        announce_in: Any = channel

        async def announce(text: str, *, allowed_mentions: Optional[discord.AllowedMentions] = None) -> Any:
            """Post the game announcement without pinging members by default."""
            return await announce_in.send(text, allowed_mentions=allowed_mentions or discord.AllowedMentions.none())

        days = max(1, min(int(days), 3650)) if days else None
        topic = clean_topic(topic)
        started = False
        game_session = QuizSession(host.id, game=game)

        def release() -> None:
            self._leave_game_channel(channel, game_session)
            self.limits.running.discard(channel.id)
            self.limits.hosts.discard(host.id)
            if game == "guess_song":
                self.limits.song_guilds.discard(guild.id)

        async def session() -> None:
            nonlocal started, announce_in
            started = True
            try:
                into = await self._reuse_thread(guild, channel, play_in, host, game_session)
                if into is not None:
                    announce_in = into
                if game == "quiz":
                    await self._play_quiz(
                        guild, channel, host, rounds, days, this_channel, announce, into, topic=topic, member_id=member_id,
                    )
                elif game == "chain":
                    await self._play_chain(guild, channel, host, homophones, announce, into)
                else:
                    await self._play_song_game(guild, channel, host, pool, rounds, announce, into)
            finally:
                # The games free these themselves, except when cancelled before their own ``try``.
                release()

        def finished(task: asyncio.Task) -> None:
            self._tasks.discard(task)
            if not started:
                # Cancelled (the cog unloaded) before the game ran: nothing else frees what it took.
                release()

        # Claimed before the task starts, so a second request right after this one is refused.
        self._claim_at(channel.id, host.id)
        self._quizzes[channel.id] = game_session
        if game == "guess_song":
            self.limits.song_guilds.add(guild.id)
        task = asyncio.create_task(session())
        game_session.task = task
        self._tasks.add(task)
        task.add_done_callback(finished)
        return None

    @game.command(name="quiz", description="A quiz about things that happened on this server")
    @app_commands.describe(
        rounds="How many questions (3-30)",
        days="Only use memories from the last this many days",
        this_channel="Only use memories from this channel",
        topic="Ask about this topic (free text)",
        member="Ask about this member",
    )
    async def quiz(
        self,
        interaction: discord.Interaction,
        rounds: app_commands.Range[int, 3, MAX_QUIZ_ROUNDS] = 5,
        days: Optional[app_commands.Range[int, 1, 3650]] = None,
        this_channel: bool = False,
        topic: Optional[app_commands.Range[str, 1, MAX_TOPIC_LENGTH]] = None,
        member: Optional[discord.Member] = None,
    ) -> None:
        """Start a quiz in this channel using the supplied memory filters."""
        guild, channel, host = interaction.guild, interaction.channel, interaction.user
        topic = clean_topic(topic)
        member_id = member.id if member is not None else None
        problem, _ = await self._start_problem("quiz", guild, channel, host)
        if problem is None and self._unloaded:
            problem = self._t(guild.id, "unavailable")
        if problem is None:
            problem = self.quiz_subject_problem(guild, member_id)
        if problem is not None:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        self._claim(interaction)
        self._quizzes[channel.id] = QuizSession(host.id, task=_current_task())
        await self._play_quiz(
            guild, channel, host, _clamp_rounds("quiz", rounds), days, this_channel, interaction.response.send_message,
            topic=topic, member_id=member_id,
        )

    @game.command(name="stop", description="Stop the game running in this channel")
    async def stop(self, interaction: discord.Interaction) -> None:
        """Stop a game from its origin channel or its playing thread."""
        session = self._quizzes.get(interaction.channel_id)
        await self._request_quiz_stop(interaction, session, confirm=True)

    # ------------------------------------------------------------ word chain
    async def handle_message(self, message: discord.Message) -> bool:
        """Plays a message in a running word chain; True when it was a move (so the bot does not chat back).

        Only messages that look like a single word count; other chatter in the channel is left alone.
        """
        if message.author.bot:
            return False
        channel_id = getattr(message.channel, "id", None)
        if channel_id in self._guesses:
            return await self._take_guess(message, self._guesses[channel_id])
        game = self._chains.get(channel_id)
        if game is None:
            return False
        word = normalise_word(message.content)
        if word is None:
            return False
        problem = game.chain.play(word, message.author.id)
        if problem is None:
            game.moved.set()
        try:
            await message.add_reaction(CHAIN_REACTIONS[problem])
        except discord.HTTPException:
            pass
        return True

    def _language(self, guild_id: int) -> str:
        get_lang = getattr(self.lang_manager, "get_server_lang", None)
        code = get_lang(str(guild_id)) if get_lang else "en_US"
        return _LANGUAGE_NAMES.get(code, "English")

    async def bot_word(self, guild: discord.Guild, chain: WordChain, host_id: Optional[int] = None) -> Optional[str]:
        """The bot's next word, checked against the rules; None when the model has none.

        Raises:
            QuotaExhausted: The host's chat quota is used up (each model attempt is charged).
        """
        orchestrator = getattr(self.bot, "orchestrator", None)
        if orchestrator is None:
            return None
        start = f"the character {last_char(chain.last_word)}"
        if chain.homophones:
            start += " (or any character with the same pinyin, tones ignored)"
        async with self.limits.model_slots:
            reply = await write_chain_word(
                orchestrator,
                str(guild.id),
                self._language(guild.id),
                start,
                chain.words[-30:],
                MAX_CJK_LENGTH,
                self._charge(host_id, guild.id),
            )
        word = normalise_word((reply or "").splitlines()[0].strip(" \"'「」『』。.!！") if reply else "")
        if word is None or chain.problem(word, BOT_PLAYER) is not None:
            return None
        return word

    async def _wait_for_move(self, game: "ChainGame", seconds: float, stop: Optional[asyncio.Event] = None) -> bool:
        """Waits for a move; False when time ran out or the game was stopped first."""
        game.moved.clear()
        waiters = [asyncio.ensure_future(game.moved.wait())]
        if stop is not None:
            waiters.append(asyncio.ensure_future(stop.wait()))
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        return game.moved.is_set()

    async def run_chain(
        self, channel: Any, guild: discord.Guild, chain: WordChain, host_id: Optional[int] = None, *,
        session: Optional[QuizSession] = None, replay: Optional[QuizAgainView] = None,
    ) -> WordChain:
        """Runs a word chain in ``channel`` until nobody continues (or it is stopped), then records the points."""
        game = ChainGame(chain)
        self._chains[channel.id] = game
        quiet = discord.AllowedMentions.none()
        started = self._now()
        stop = session.stopped if session is not None else None
        view = StopView(self, guild.id, session) if session is not None else None
        first: Any = None
        try:
            extra = {"view": view} if view is not None else {}
            first = await channel.send(self._t(guild.id, "chain_first", word=chain.first_word), allowed_mentions=quiet, **extra)
            half = self.chain_idle_seconds / 2
            while self._now() - started < self.chain_max_seconds and not (stop is not None and stop.is_set()):
                if await self._wait_for_move(game, half, stop):
                    continue
                if stop is not None and stop.is_set():
                    break
                if chain.last_player != BOT_PLAYER:
                    seen = len(chain.words)
                    try:
                        word = await self.bot_word(guild, chain, host_id)
                    except QuotaExhausted:
                        await channel.send(self._t(guild.id, "chain_out_of_quota"), allowed_mentions=quiet)
                        break
                    if stop is not None and stop.is_set():
                        break
                    if len(chain.words) != seen:
                        continue  # someone played while the bot was thinking
                    if word is not None and chain.play(word, BOT_PLAYER) is None:
                        await channel.send(self._t(guild.id, "chain_bot_move", word=word), allowed_mentions=quiet)
                        continue
                if await self._wait_for_move(game, half, stop):
                    continue
                break
        finally:
            self._chains.pop(channel.id, None)
            if view is not None:
                view.stop()
                await self._remove_view(first)
        self.record_scores(guild, channel, "chain", chain.points())
        stopped_by = session.stopped_by if session is not None else None
        embed = self.chain_result_embed(guild.id, chain, stopped_by)
        if replay is not None:
            await self._post_final(channel, embed, replay)
        else:
            await channel.send(embed=embed, allowed_mentions=quiet)
        return chain

    async def _remove_view(self, message: Any) -> None:
        """Takes the Stop button off a game message when it can still be edited."""
        if message is None:
            return
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            # The game is over anyway; a stale button only answers that nothing is running.
            self.logger.exception("Could not remove the stop button", exc_info=True)

    def chain_result_embed(self, guild_id: int, chain: WordChain, stopped_by: Optional[int] = None) -> discord.Embed:
        played = len(chain.words) - 1
        title = (
            self._game_text(guild_id, "stopped_title", "chain")
            if stopped_by is not None else self._t(guild_id, "chain_over_title")
        )
        description = self._t(guild_id, "chain_over", count=played, last=chain.last_word)
        if stopped_by is not None:  # embed titles do not render mentions, descriptions do
            description = self._t(guild_id, "stopped_by", user=f"<@{stopped_by}>") + "\n" + description
        embed = discord.Embed(title=title, description=description)
        if played:
            shown = chain.words[-20:]
            text = " → ".join(shown)
            embed.add_field(
                name=self._t(guild_id, "chain_words"),
                value=("… → " if len(shown) < len(chain.words) else "") + text[:1000],
                inline=False,
            )
        ranking = sorted(chain.counts().items(), key=lambda item: (-item[1], item[0]))[:5]
        if ranking:
            embed.add_field(
                name=self._t(guild_id, "standings"),
                value="\n".join(
                    self._t(guild_id, "chain_player", user=f"<@{user_id}>", count=count) for user_id, count in ranking
                ),
                inline=False,
            )
        return embed

    def starter_word(self, guild_id: int) -> str:
        words = [w for w in (normalise_word(w) for w in self._t(guild_id, "chain_starters").split(",")) if w]
        return random.choice(words) if words else "apple"

    @game.command(name="chain", description="Word chain: start each word with the last character of the one before")
    @app_commands.describe(homophones="Also accept a character with the same pronunciation (Chinese)")
    async def chain(self, interaction: discord.Interaction, homophones: bool = False) -> None:
        guild, channel, host = interaction.guild, interaction.channel, interaction.user
        problem, _ = await self._start_problem("chain", guild, channel, host)
        if problem is None and self._unloaded:
            problem = self._t(guild.id, "unavailable")
        if problem is not None:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        self._claim(interaction)
        self._quizzes[channel.id] = QuizSession(host.id, game="chain", task=_current_task())
        await self._play_chain(guild, channel, interaction.user, homophones, interaction.response.send_message)

    async def _play_chain(
        self, guild: Any, channel: Any, host: Any, homophones: bool, announce: Callable[..., Awaitable[Any]], into: Any = None,
    ) -> None:
        """Runs a claimed word chain from its rules (``announce``) to the end, then frees the channel."""
        use_homophones = homophones and homophones_available()
        playing = channel
        session: Optional[QuizSession] = None
        try:
            session = self._quizzes[channel.id]
            key = "chain_rules_homophones" if use_homophones else "chain_rules"
            text = self._t(guild.id, key, user=host.mention, seconds=int(self.chain_idle_seconds))
            if homophones and not use_homophones:
                text += "\n" + self._t(guild.id, "chain_no_homophones")
            await announce(text)
            playing = await self._enter_game_channel(guild, channel, host, session, into)
            replay = QuizAgainView(
                self, guild, channel, 5, None, False, game="chain", homophones=homophones,
                play_in=playing if playing.id != channel.id else None,
            )
            await self.run_chain(
                playing, guild, WordChain(self.starter_word(guild.id), homophones=use_homophones), host.id,
                session=session, replay=replay,
            )
        except discord.Forbidden:
            self.logger.exception("Discord refused a word chain operation", exc_info=True)
            await self._notify_quiz_forbidden(guild.id, channel, host, "chain")
        except Exception as error:
            self.logger.error("games: the word chain failed", exc_info=True)
            await func.report_error(error, "games: word chain")
            try:
                await playing.send(self._t(guild.id, "failed"))
            except discord.HTTPException:
                pass
        finally:
            if session is not None:
                self._leave_game_channel(channel, session)
            self._release_at(channel.id, host.id)

    # ------------------------------------------------------------ guess the song
    async def _take_guess(self, message: discord.Message, guess_round: "GuessRound") -> bool:
        """Checks a guess; the first correct one wins the round. Messages to the bot itself are let through."""
        bot_user = getattr(self.bot, "user", None)
        if bot_user is not None and bot_user.id in getattr(message, "raw_mentions", []):
            return False
        if guess_round.winner is None and song_guess.is_correct(message.content, guess_round.title):
            guess_round.winner = (message.author.id, self._now() - guess_round.started_at)
            guess_round.solved.set()
            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
        return True

    async def public_songs(self, guild: Any, music: Any, here_id: int) -> Optional[List[tuple]]:
        """``(video_id, title)`` of the songs a game in channel ``here_id`` may use, most played first.

        The rule of the popular songs chart: a play counts only when everyone could have heard it
        in its voice channel and everyone can read its text channel (or it is ``here_id``, whose
        readers see the game anyway), and not when a hidden member asked for it. Plays logged
        without their channels do not count. None when the play log or the opt-out list cannot be
        read.
        """
        # Imported here: the AI tools package loads much more than the games need.
        from llm.tools.activity_tools import rank_public_plays

        try:
            rows = await asyncio.to_thread(music._taste_store.plays_with_places, guild.id, 0, float("inf"))
        except Exception:
            self.logger.error("games: could not read the play log", exc_info=True)
            return None
        # Read last, so someone who just hid is left out; the channels are checked after it, without awaiting.
        hidden = await asyncio.to_thread(self._hidden_ids, guild)
        if hidden is None:
            return None
        return [(video_id, title) for video_id, title, *_ in rank_public_plays(rows, guild, hidden, here_id, len(rows))]

    async def song_pool(self, guild: Any, music: Any, here_id: int) -> Optional[List[tuple]]:
        """The most played of ``public_songs``, shuffled (None when they cannot be read)."""
        songs = await self.public_songs(guild, music, here_id)
        if songs is None:
            return None
        pool = [(video_id, title) for video_id, title in songs if video_id and title][:SONG_POOL_SIZE]
        random.shuffle(pool)
        return pool

    async def _wait_solved(self, guess_round: "GuessRound", seconds: float, stop: Optional[asyncio.Event] = None) -> bool:
        """Waits for a right guess; False when time ran out or the game was stopped first."""
        waiters = [asyncio.ensure_future(guess_round.solved.wait())]
        if stop is not None:
            waiters.append(asyncio.ensure_future(stop.wait()))
        try:
            await asyncio.wait(waiters, timeout=max(0.0, seconds), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        return guess_round.solved.is_set()

    async def play_round(
        self, channel: Any, guild: discord.Guild, voice_client: Any, music: Any, song: dict,
        stop: Optional[asyncio.Event] = None,
    ) -> "GuessRound":
        """Plays one clip and takes guesses until someone is right, time is up or the game is stopped."""
        start = song_guess.clip_start(song.get("duration"))
        volume = music.state_manager.get_state(guild.id).volume
        source = music.audio_manager.create_audio_source(song, volume=volume, start_offset=start)
        guess_round = GuessRound(song.get("title") or "", self._now())

        def stop_clip() -> None:
            # Only the game's own clip (playing, or paused from the music controls); other music keeps playing.
            if getattr(voice_client, "source", None) is source and (voice_client.is_playing() or voice_client.is_paused()):
                voice_client.stop()

        # Music may have started (and been paused) while the stream was looked up; play() would replace it.
        if voice_client.is_playing() or voice_client.is_paused():
            raise discord.ClientException("Music is playing")
        if not voice_client.is_connected():
            raise discord.ClientException("Not connected to voice")
        voice_client.play(source)
        self._guesses[channel.id] = guess_round
        try:
            if not await self._wait_solved(guess_round, self.clip_seconds, stop):
                stop_clip()
                if stop is None or not stop.is_set():
                    await self._wait_solved(guess_round, self.guess_seconds - self.clip_seconds, stop)
        finally:
            self._guesses.pop(channel.id, None)
            stop_clip()
        return guess_round

    @staticmethod
    def _music_busy(voice_client: Any, music: Any, guild_id: int) -> bool:
        """Whether music is playing, paused or queued in the guild."""
        playing = voice_client is not None and (voice_client.is_playing() or voice_client.is_paused())
        return playing or not music.queue_manager.is_queue_empty(guild_id)

    def song_round_embed(self, guild_id: int, number: int, total: int, song: dict, host: Any) -> discord.Embed:
        """The question: a Discord-native countdown, the song's length (not its title), the clip and the scoring."""
        deadline = f"<t:{int(self._now() + self.guess_seconds)}:R>"
        embed = discord.Embed(
            title=self._t(guild_id, "song_round_title", number=number, total=total),
            description=self._t(guild_id, "song_round", time=deadline),
        )
        if song.get("duration"):
            embed.add_field(name=self._t(guild_id, "song_length"), value=_clock(song["duration"]), inline=True)
        embed.add_field(
            name=self._t(guild_id, "song_clip"),
            value=self._t(guild_id, "song_clip_value", clip=int(self.clip_seconds)),
            inline=True,
        )
        mention = getattr(host, "mention", None)
        if mention:
            embed.add_field(name=self._t(guild_id, "song_host"), value=mention, inline=True)
        embed.set_footer(text=self._t(
            guild_id, "song_round_footer", points=song_guess.points_for(0.0)
        ))
        return embed

    def song_answer_embed(
        self, guild_id: int, number: int, total: int, song: dict, guess_round: "GuessRound", scoreboard: QuizScoreboard,
        *, interrupted: bool = False, named: bool = True,
    ) -> discord.Embed:
        """The result of a round; with ``named`` False the song is not identified."""
        if not named:
            song = {}
        name = song_guess.answer_name(song.get("title") or "")
        embed = discord.Embed(
            title=self._t(guild_id, "song_round_title", number=number, total=total),
            description=(
                self._t(guild_id, "song_answer", title=name[:200], url=song.get("url") or "")
                if named else self._t(guild_id, "song_withheld")
            ),
        )
        if interrupted:
            result = self._t(guild_id, "round_stopped")
        elif guess_round.winner is not None:
            user_id, elapsed = guess_round.winner
            result = self._t(guild_id, "song_winner", user=f"<@{user_id}>", seconds=f"{elapsed:.1f}")
        else:
            result = self._t(guild_id, "song_nobody")
        embed.add_field(name=self._t(guild_id, "result"), value=result, inline=False)
        details = [
            text for text in (
                song.get("author") if song.get("author") not in (None, "未知上傳者") else None,
                _clock(song["duration"]) if song.get("duration") else None,
            ) if text
        ]
        views = song.get("views")
        if isinstance(views, int) and views > 0:
            details.append(self._t(guild_id, "song_views", views=f"{views:,}"))
        if details:
            embed.add_field(name=self._t(guild_id, "song_info"), value=" · ".join(str(d) for d in details)[:1024], inline=False)
        standings = self.standings_text(scoreboard)
        if standings:
            embed.add_field(name=self._t(guild_id, "standings"), value=standings, inline=False)
        if song.get("thumbnail"):
            embed.set_thumbnail(url=song["thumbnail"])
        return embed

    async def run_song_game(
        self, channel: Any, guild: discord.Guild, voice_client: Any, music: Any, pool: List[tuple], rounds: int, user: Any,
        *, session: Optional[QuizSession] = None, replay: Optional[QuizAgainView] = None, here_id: Optional[int] = None,
    ) -> QuizScoreboard:
        """Plays up to ``rounds`` clips from ``pool`` (until stopped) and records the points.

        ``here_id`` is the channel the game was started in (``channel`` may be its thread). Each
        song is checked against ``public_songs`` again before its clip and before its answer:
        permissions and opt-outs can change during a game.
        """
        scoreboard = QuizScoreboard()
        quiet = discord.AllowedMentions.none()
        context = PlaybackContext(guild=guild, channel=channel, user=user)
        stop = session.stopped if session is not None else None
        here_id = channel.id if here_id is None else here_id
        number = 0
        skipped = 0
        withheld = 0
        for video_id, _ in pool[: rounds * 2]:  # a few songs may not be playable any more
            if number >= rounds or (stop is not None and stop.is_set()):
                break
            if self._music_busy(voice_client, music, guild.id):
                await channel.send(self._t(guild.id, "song_interrupted"), allowed_mentions=quiet)
                break
            song = await self._song_for_round(music, guild.id, f"https://www.youtube.com/watch?v={video_id}", context)
            if not song:
                skipped += 1
                continue
            allowed = await self.public_songs(guild, music, here_id)
            if allowed is None or video_id not in {allowed_id for allowed_id, _ in allowed}:
                await self._drop_downloaded_clip(music, guild.id, song)
                if allowed is None:
                    await channel.send(self._t(guild.id, "song_unchecked"), allowed_mentions=quiet)
                    break
                withheld += 1
                continue
            number += 1
            view = StopView(self, guild.id, session) if session is not None else None
            extra = {"view": view} if view is not None else {}
            round_message = await channel.send(
                embed=self.song_round_embed(guild.id, number, rounds, song, user),
                allowed_mentions=quiet,
                **extra,
            )
            try:
                guess_round = await self.play_round(channel, guild, voice_client, music, song, stop)
            except discord.ClientException:  # someone started music right before the clip
                await channel.send(self._t(guild.id, "song_interrupted"), allowed_mentions=quiet)
                break
            finally:
                if view is not None:
                    view.stop()
                    await self._remove_view(round_message)
                await self._drop_downloaded_clip(music, guild.id, song)
            interrupted = stop is not None and stop.is_set() and guess_round.winner is None
            if guess_round.winner is not None:
                user_id, elapsed = guess_round.winner
                scoreboard.add({user_id: song_guess.points_for(elapsed)})
            allowed = await self.public_songs(guild, music, here_id)
            named = allowed is not None and video_id in {allowed_id for allowed_id, _ in allowed}
            await channel.send(
                embed=self.song_answer_embed(
                    guild.id, number, rounds, song, guess_round, scoreboard, interrupted=interrupted, named=named,
                ),
                allowed_mentions=quiet,
            )
            if stop is not None and stop.is_set():
                break
            if number < rounds:
                await _pause(stop, self.pause_seconds)
        if not number and skipped:
            self.logger.warning("games: guess the song could not load any of %d songs", skipped)
            await channel.send(self._t(guild.id, "song_no_clips"), allowed_mentions=quiet)
        elif not number and withheld:
            await channel.send(self._t(guild.id, "song_not_enough", count=MIN_SONGS), allowed_mentions=quiet)
        self.record_scores(guild, channel, "guess_song", scoreboard.totals)
        stopped_by = session.stopped_by if session is not None else None
        description = self.standings_text(scoreboard) or self._t(guild.id, "final_none")
        if stopped_by is not None:  # embed titles do not render mentions, descriptions do
            description = self._t(guild.id, "stopped_by", user=f"<@{stopped_by}>") + "\n" + description
        final = discord.Embed(
            title=(
                self._game_text(guild.id, "stopped_title", "guess_song")
                if stopped_by is not None else self._t(guild.id, "final_title")
            ),
            description=description,
        )
        if replay is not None and number:
            await self._post_final(channel, final, replay)
        else:
            await channel.send(embed=final, allowed_mentions=quiet)
        return scoreboard

    async def _song_for_round(self, music: Any, guild_id: int, url: str, context: PlaybackContext) -> Optional[dict]:
        """A playable song entry: the stream if YouTube gives one, else the downloaded file (None when neither works)."""
        song, error = await music.youtube.resolve_stream(url, context)
        if song or error:
            return song
        # Streaming is only an optimisation; the download path tries more player clients.
        _, folder = music._get_guild_folder(guild_id)
        song, error = await music.youtube.download_audio(url, folder, context)
        if error:
            self.logger.warning("games: guess the song could not download %s: %s", url, error)
        return song

    @staticmethod
    async def _drop_downloaded_clip(music: Any, guild_id: int, song: dict) -> None:
        """Deletes a clip's file once its round is over (streamed songs have none)."""
        if song.get("file_path"):
            await music.audio_manager.delete_file(guild_id, song["file_path"])

    @game.command(name="guess_song", description="Guess the song from a short clip of what this server listened to")
    @app_commands.describe(rounds="How many songs (3-10)")
    async def guess_song(self, interaction: discord.Interaction, rounds: app_commands.Range[int, 3, 10] = 5) -> None:
        guild, channel = interaction.guild, interaction.channel
        text, pool = await self._song_problem(guild, channel, interaction.user)
        if not text and self._unloaded:
            # Unloaded while the pool was read: nobody would be listening for the answers.
            text = self._t(guild.id, "unavailable")
        if text:
            await interaction.response.send_message(text, ephemeral=True)
            return
        self._claim(interaction)
        self.limits.song_guilds.add(guild.id)
        self._quizzes[channel.id] = QuizSession(interaction.user.id, game="guess_song", task=_current_task())
        await self._play_song_game(guild, channel, interaction.user, pool, rounds, interaction.response.send_message)

    async def _song_problem(self, guild: Any, channel: Any, host: Any) -> Tuple[Optional[str], list]:
        """Why guess the song cannot start (the text to tell the host), or None, and the song pool.

        The play log is read on a worker thread, then everything is checked again: another game or
        music may have started meanwhile.
        """
        problem = self._song_check(guild, channel, host, None)
        if problem is not None:
            return problem, []
        pool = await self.song_pool(guild, self.bot.get_cog("YTMusic"), channel.id)
        if pool is None:
            return self._t(guild.id, "song_unchecked"), []
        problem = self._song_check(guild, channel, host, pool)
        return problem, pool if problem is None else []

    def _song_check(self, guild: Any, channel: Any, host: Any, pool: Optional[list]) -> Optional[str]:
        """The text telling the host why guess the song cannot start, or None (``pool``: None when not read yet)."""
        voice = getattr(host, "voice", None)
        music = self.bot.get_cog("YTMusic")
        problem = None
        if voice is None or voice.channel is None:
            problem = "song_need_voice"
        elif music is None or getattr(music, "youtube", None) is None:
            problem = "song_unavailable"
        elif guild.id in self.limits.song_guilds:
            problem = "song_other_game"
        elif self._music_busy(guild.voice_client, music, guild.id):
            problem = "song_music_playing"
        elif pool is not None and len(pool) < MIN_SONGS:
            problem = "song_not_enough"
        if problem:
            return self._t(guild.id, problem, count=MIN_SONGS)
        return self._busy_at(guild.id, channel, host.id) or self._game_permission_problem(guild, channel, "guess_song")

    async def _play_song_game(
        self, guild: Any, channel: Any, host: Any, pool: list, rounds: int, announce: Callable[[str], Awaitable[Any]],
        into: Any = None,
    ) -> None:
        """Runs a claimed song game (channel, host and guild taken) to the end, then hands everything back."""
        music = self.bot.get_cog("YTMusic")
        voice = host.voice
        voice_client = guild.voice_client
        joined = False
        playing = channel
        session: Optional[QuizSession] = None
        # The music player's idle timer would disconnect the borrowed connection mid-game.
        timer_paused = voice_client is not None and await self._pause_disconnect_timer(music, guild.id)
        try:
            session = self._quizzes[channel.id]
            await announce(self._t(guild.id, "song_preparing", user=host.mention, rounds=rounds, channel=voice.channel.mention))
            playing = await self._enter_game_channel(guild, channel, host, session, into)
            replay = QuizAgainView(
                self, guild, channel, rounds, None, False, game="guess_song",
                play_in=playing if playing.id != channel.id else None,
            )
            if voice_client is None:
                voice_client = await voice.channel.connect()
                joined = True
            elif voice_client.channel != voice.channel:
                await voice_client.move_to(voice.channel)
            await self.run_song_game(
                playing, guild, voice_client, music, pool, min(rounds, len(pool)), host, session=session, replay=replay,
                here_id=channel.id,
            )
        except discord.Forbidden:
            self.logger.exception("Discord refused a guess the song operation", exc_info=True)
            await self._notify_quiz_forbidden(guild.id, channel, host, "guess_song")
        except Exception as error:
            self.logger.error("games: guess the song failed", exc_info=True)
            await func.report_error(error, "games: guess the song")
            try:
                await playing.send(self._t(guild.id, "failed"))
            except discord.HTTPException:
                pass
        finally:
            try:
                await self._finish_song_game_at(guild, channel, host, voice_client, music, joined, timer_paused)
            finally:
                if session is not None:
                    self._leave_game_channel(channel, session)

    @staticmethod
    async def _pause_disconnect_timer(music: Any, guild_id: int) -> bool:
        """Cancels the music player's pending idle disconnect; True when there was one."""
        timers = getattr(music, "disconnect_timers", {})
        timer = timers.get(guild_id)
        if timer is None or timer.done():
            return False
        await music._cancel_disconnect_timer(guild_id)
        return True

    async def _finish_song_game(
        self, interaction: discord.Interaction, voice_client: Any, music: Any, joined: bool, restart_timer: bool = False
    ) -> None:
        """Hands the voice channel back, then frees the server for another song game (not before)."""
        await self._finish_song_game_at(
            interaction.guild, interaction.channel, interaction.user, voice_client, music, joined, restart_timer
        )

    async def _finish_song_game_at(
        self, guild: Any, channel: Any, host: Any, voice_client: Any, music: Any, joined: bool, restart_timer: bool = False
    ) -> None:
        try:
            await self._hand_back_voice(guild, channel, voice_client, music, joined, host, restart_timer)
        finally:
            self._release_at(channel.id, host.id)
            self.limits.song_guilds.discard(guild.id)

    async def _hand_back_voice(
        self, guild: Any, channel: Any, voice_client: Any, music: Any, joined: bool, user: Any, restart_timer: bool = False
    ) -> None:
        """After the game: start songs queued with /play meanwhile, leave a channel joined only for the
        game, or restart the music player's idle timer that the game paused."""
        if voice_client is None or voice_client.is_playing() or voice_client.is_paused():
            return
        try:
            if not music.queue_manager.is_queue_empty(guild.id):
                await music.play_next(PlaybackContext(guild=guild, channel=channel, user=user))
            elif joined:
                await voice_client.disconnect()
            elif restart_timer:
                from .music import QUEUE_END_DISCONNECT_SECONDS

                await music._start_disconnect_timer(guild.id, QUEUE_END_DISCONNECT_SECONDS)
        except Exception:
            self.logger.warning("games: could not hand the voice channel back to the music player", exc_info=True)


def _clamp_rounds(game: str, rounds: int) -> int:
    """Keep rounds within the requested game's allowed range."""
    return max(3, min(int(rounds), MAX_QUIZ_ROUNDS if game == "quiz" else MAX_OTHER_ROUNDS))


def _clock(seconds: Any) -> str:
    """``125`` -> ``2:05`` (``1:02:05`` from an hour)."""
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


async def _pause(stop: Optional[asyncio.Event], seconds: float) -> None:
    """Sleeps between rounds, or less when the game is stopped."""
    if stop is None:
        await asyncio.sleep(seconds)
    elif not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            return  # the pause elapsed normally


def _current_task() -> Optional[asyncio.Task]:
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running loop
        return None


class GameLimits:
    """What is running across the bot: channels with a game, hosts, guilds with a song game, model slots."""

    def __init__(self) -> None:
        self.running: Set[int] = set()
        # Players currently hosting a game: one game per player at a time, across channels.
        self.hosts: Set[int] = set()
        # Guess the song uses the guild's one voice connection.
        self.song_guilds: Set[int] = set()
        self.model_slots = asyncio.Semaphore(MAX_MODEL_CALLS)


class GuessRound:
    """One clip: its title, when it started, and the first correct guess ``(user_id, seconds)``."""

    def __init__(self, title: str, started_at: float) -> None:
        self.title = title
        self.started_at = started_at
        self.winner: Optional[tuple] = None
        self.solved = asyncio.Event()


class ChainGame:
    """A running word chain and a signal set on every accepted word."""

    def __init__(self, chain: WordChain) -> None:
        self.chain = chain
        self.moved = asyncio.Event()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GamesCog(bot))
