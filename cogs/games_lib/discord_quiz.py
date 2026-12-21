"""Discord messages, interactions, and model calls for the server quiz."""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord

from addons.visibility import audience_can_read, can_read
from function import func
from llm.game_writer import QuotaExhausted, write_question

from .quiz import (
    AttemptBudgetExhausted,
    MAX_MODEL_CALLS,
    MAX_QUIZ_ROUNDS,
    OPTION_COUNT,
    QUOTA_WAIT_LIMIT_SECONDS,
    QuestionFeed,
    QuizQuestion,
    QuizRound,
    QuizScoreboard,
    QuizSession,
    QuizLimits,
    clean_topic,
    normalise_quiz_text,
    parse_question,
    similarity,
    usable_memory,
)
from .quiz_background import QuizKnowledge, compose_background

if TYPE_CHECKING:
    from ..games import GamesCog

LETTERS = "ABCD"
# Names of real members offered to the model as possible wrong options.
PROMPT_NAME_COUNT = 30
_QUIZ_LANGUAGES = {
    "zh_TW": "Traditional Chinese (繁體中文, never Simplified)", "zh_CN": "Simplified Chinese",
    "ja_JP": "Japanese", "en_US": "English",
}
REPLAY_SECONDS = 180
THREAD_TYPES = (discord.ChannelType.public_thread, discord.ChannelType.private_thread, discord.ChannelType.news_thread)
QUIZ_CONTROL_PERMISSIONS = ("administrator", "manage_guild", "manage_channels", "manage_threads")


class QuizView(discord.ui.View):
    """Answer, Skip, and Stop buttons on an active quiz question."""

    def __init__(self, cog: GamesCog, guild_id: int, quiz_round: QuizRound, session: QuizSession | None = None) -> None:
        """Build buttons for one question and its running quiz."""
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.round = quiz_round
        self.session = session
        for index in range(OPTION_COUNT):
            button = discord.ui.Button(label=LETTERS[index], style=discord.ButtonStyle.primary)
            button.callback = self._answer_callback(index)
            self.add_item(button)
        if session is not None:
            skip = discord.ui.Button(label=cog._t(guild_id, "skip_button"), style=discord.ButtonStyle.secondary, row=1)
            skip.callback = self._skip_quiz_round
            self.add_item(skip)
            stop = discord.ui.Button(label=cog._t(guild_id, "stop_button"), style=discord.ButtonStyle.danger, row=1)
            stop.callback = self._stop_quiz
            self.add_item(stop)

    def _answer_callback(self, index: int) -> Callable[[discord.Interaction], Awaitable[None]]:
        """Build the interaction callback for an answer option."""
        async def callback(interaction: discord.Interaction) -> None:
            """Acknowledge the player's first answer during the active round."""
            if self.is_finished() or self.round.advance.is_set() or (self.session is not None and self.session.stopped.is_set()):
                await interaction.response.defer()
                return
            first = self.round.answer(interaction.user.id, index, self.cog._now())
            key = "answered" if first else "already_answered"
            await interaction.response.send_message(self.cog._t(self.guild_id, key, letter=LETTERS[index]), ephemeral=True)

        return callback

    async def _stop_quiz(self, interaction: discord.Interaction) -> None:
        """Use the same authorization as the slash command."""
        await self.cog._request_quiz_stop(interaction, self.session)

    async def _skip_quiz_round(self, interaction: discord.Interaction) -> None:
        """Close the answer window early for the host or a moderator."""
        if self.session is None or self.is_finished():
            await interaction.response.defer()
            return
        if not self.cog._may_control_quiz(interaction, self.session):
            await interaction.response.send_message(self.cog._t(self.guild_id, "skip_not_allowed"), ephemeral=True)
            return
        if not self.session.stopped.is_set():
            self.round.advance.set()
        await interaction.response.defer()


class StopView(discord.ui.View):
    """A Stop button for a running word chain or guess the song game."""

    def __init__(self, cog: GamesCog, guild_id: int, session: QuizSession) -> None:
        """Build the button for one running game."""
        super().__init__(timeout=None)
        self.cog = cog
        self.session = session
        stop = discord.ui.Button(label=cog._t(guild_id, "stop_button"), style=discord.ButtonStyle.danger)
        stop.callback = self._stop
        self.add_item(stop)

    async def _stop(self, interaction: discord.Interaction) -> None:
        """Use the same authorization as the slash command."""
        await self.cog._request_quiz_stop(interaction, self.session)


class QuizAgainView(discord.ui.View):
    """One successful replay of a game with the same options and a new host (whoever presses the button)."""

    def __init__(
        self, cog: GamesCog, guild: discord.Guild, origin: Any, rounds: int, days: int | None, this_channel: bool,
        game: str = "quiz", homophones: bool = False, play_in: Any = None, topic: str = "",
        member_id: int | None = None,
    ) -> None:
        """Remember the origin and options needed to start the next game.

        ``play_in`` is the thread the finished game was played in; the replay goes back there.
        """
        super().__init__(timeout=REPLAY_SECONDS)
        self.cog = cog
        self.guild = guild
        self.origin = origin
        self.rounds = rounds
        self.days = days
        self.this_channel = this_channel
        self.game = game
        self.homophones = homophones
        self.play_in = play_in
        self.topic = topic
        self.member_id = member_id
        self.message: discord.Message | None = None
        self.pending = False
        self.done = False
        button = discord.ui.Button(label=cog._t(guild.id, "again_button"), style=discord.ButtonStyle.success)
        button.callback = self._play_again
        self.add_item(button)

    def close(self) -> None:
        """Disable replay and release the cog's reference to the view."""
        self.done = True
        self.stop()
        self.cog._quiz_replays.discard(self)

    async def _play_again(self, interaction: discord.Interaction) -> None:
        """Acknowledge first, then try to reserve a quiz for this member."""
        if self.pending or self.done:
            await interaction.response.defer()
            return
        self.pending = True
        try:
            await interaction.response.defer()
            if self.done:
                return
            try:
                problem = await self.cog.start_game(
                    self.game, self.guild, self.origin, interaction.user, self.rounds,
                    homophones=self.homophones, days=self.days, this_channel=self.this_channel, play_in=self.play_in,
                    **({"topic": self.topic, "member_id": self.member_id} if self.game == "quiz" else {}),
                )
            except Exception:
                # Leave the button available when admission itself fails.
                self.cog.logger.exception("Could not start the game replay", exc_info=True)
                problem = self.cog._t(self.guild.id, "failed")
            if problem is not None:
                await interaction.followup.send(problem[:2000], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            self.close()
            await self._remove_button()
        finally:
            self.pending = False

    async def _remove_button(self) -> None:
        """Take the button off the final message when it is available."""
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                # The replay is already closed even if its message was deleted or cannot be edited.
                self.cog.logger.exception("Could not remove the quiz replay button", exc_info=True)

    async def on_timeout(self) -> None:
        """Expire an unused replay and remove its button."""
        self.close()
        await self._remove_button()


async def _wait_for_stop(stopper: asyncio.Event | None, seconds: float) -> None:
    """Wait for the normal delay or return as soon as a stop is requested."""
    if stopper is None:
        await asyncio.sleep(seconds)
    elif not stopper.is_set():
        try:
            async with asyncio.timeout(seconds):
                await stopper.wait()
        except TimeoutError:
            return  # The round or pause elapsed normally.


async def _wait_for_either(signal: asyncio.Event, stopper: asyncio.Event | None, seconds: float) -> None:
    """Wait up to the given delay for either quiz event."""
    if stopper is None:
        await _wait_for_stop(signal, seconds)
    elif not (signal.is_set() or stopper.is_set()):
        async with asyncio.TaskGroup() as waiters:
            _, pending = await asyncio.wait(
                (waiters.create_task(signal.wait()), waiters.create_task(stopper.wait())),
                timeout=seconds, return_when=asyncio.FIRST_COMPLETED,
            )
            for waiter in pending:
                waiter.cancel()


class QuizGameMixin:
    """Quiz implementation used by the games cog's command and offer entry points."""

    async def make_questions(
        self,
        guild: discord.Guild,
        count: int,
        channel_id: str | None = None,
        since: float | None = None,
        here: int | None = None,
        host_id: int | None = None,
        topic: str = "",
        member_id: int | None = None,
    ) -> list[QuizQuestion]:
        """Collect a quiz stream for callers that need a prewritten list.

        Raises:
            QuotaExhausted: The host ran out of quota before a question was written.
        """
        questions: list[QuizQuestion] = []
        try:
            async for question in self.question_stream(
                guild, count, channel_id, since, here, host_id, topic=topic, member_id=member_id,
            ):
                questions.append(question)
        except QuotaExhausted:
            if not questions:
                raise
            # A prewritten quiz can still play its collected questions.
            self.logger.exception("Quiz writer ran out of quota after collecting questions", exc_info=True)
        return questions

    async def question_stream(
        self,
        guild: discord.Guild,
        count: int,
        channel_id: str | None = None,
        since: float | None = None,
        here: int | None = None,
        host_id: int | None = None,
        *,
        stopper: asyncio.Event | None = None,
        topic: str = "",
        member_id: int | None = None,
    ) -> AsyncGenerator[QuizQuestion, None]:
        """Yield unique questions as model replies arrive from eligible memories.

        Args:
            guild: Server whose memories may be sampled.
            count: Number of questions requested, capped at the quiz maximum.
            channel_id: Restrict sampling to this channel, if specified.
            since: Earliest memory timestamp, if specified.
            here: Origin channel whose memories may be shown to its own audience.
            host_id: Member to charge for model attempts.
            stopper: Signal that ends generation, including any quota wait.
            topic: Free-text subject the host asked for; memories are searched for it.
            member_id: Member the quiz is about (only memories they took part in); never a hidden member.

        Yields:
            A grounded question with a new question text and correct answer.

        Raises:
            QuotaExhausted: The host's quota requires a wait beyond the quiz limit.
        """
        store, orchestrator = self._memory_store(), getattr(self.bot, "orchestrator", None)
        count = min(count, MAX_QUIZ_ROUNDS)
        if store is None or orchestrator is None or count <= 0 or (stopper is not None and stopper.is_set()):
            return
        limits: QuizLimits = getattr(self, "quiz_limits", None) or QuizLimits()
        topic = clean_topic(topic)
        hidden = list(self.store.optouts(guild.id))
        names, banned = self._quiz_member_names(guild)
        focus = ""
        if member_id is not None:
            subject = guild.get_member(int(member_id))
            hidden_ids = self._hidden_ids(guild)
            # Fail closed: an unreadable opt-out list, a hidden member, a bot or a stranger gives no questions.
            if subject is None or getattr(subject, "bot", False) or hidden_ids is None or subject.id in hidden_ids:
                return
            focus = f"questions about the member named {clean_topic(subject.display_name, 40)}"
            member_id = subject.id
        # A topic naming a hidden member would steer the quiz to them: no questions at all.
        folded_topic = normalise_quiz_text(topic)
        if topic and any(name in folded_topic for name in banned):
            return
        if topic:
            focus = f"{focus}; topic: {topic}" if focus else f"topic: {topic}"
        wanted = count * limits.candidate_ratio
        if topic:
            memories = await self._topic_memories(store, guild, topic, wanted, channel_id, since, member_id)
        else:
            memories = await self._sample_memories(store, guild, wanted, channel_id, since, member_id)
        prompt_names = random.sample(sorted(names.values()), min(PROMPT_NAME_COUNT, len(names)))
        language, cjk = self._quiz_language(guild.id)
        # Every model attempt (a fallback model's too) counts against the host's quota, so they are capped.
        calls_left = math.ceil(count * limits.max_call_ratio)
        contents: set[str] = set()
        candidates: list[Any] = []
        for memory in memories:
            metadata = memory.metadata or {}
            content = normalise_quiz_text(memory.content)
            if content in contents or not usable_memory(metadata, memory.content, hidden):
                continue
            if self._may_show(guild, metadata.get("channel_id"), here):
                contents.add(content)
                candidates.append(memory)

        # Notes may name hidden members, so without a readable opt-out list the writer gets no background.
        background_chars = limits.background_chars if self._hidden_ids(guild) is not None else 0
        knowledge = await self._quiz_knowledge(guild, candidates, background_chars)
        host_charge = self._charge(host_id, guild.id)

        def charge() -> float:
            """Charge the host for one model attempt (fallback models included) and count it against the budget."""
            nonlocal calls_left
            if calls_left <= 0:
                raise AttemptBudgetExhausted
            retry_after = host_charge() if host_charge is not None else 0
            if not retry_after:
                calls_left -= 1
            return retry_after

        out_of_quota: QuotaExhausted | None = None
        quota_ended = asyncio.Event()
        accepted_questions: dict[str, str] = {}
        answers: set[str] = set()

        def writing_allowed() -> bool:
            """Return whether another model attempt may start."""
            return calls_left > 0 and not quota_ended.is_set() and (stopper is None or not stopper.is_set())

        async def one(memory: Any) -> QuizQuestion | None:
            """Write and validate a candidate with the bot-wide model limit."""
            nonlocal out_of_quota, calls_left
            background = compose_background(memory, candidates, knowledge, banned, background_chars)
            # A rejected reply gets one more try on the same memory (it costs another model attempt).
            rejected = 0
            while writing_allowed():
                try:
                    async with self.limits.model_slots:
                        if not writing_allowed():
                            return None
                        reply = await write_question(
                            orchestrator, str(guild.id), memory.content, charge, avoid=tuple(accepted_questions.values()),
                            language=language, member_names=prompt_names, background=background, focus=focus,
                        )
                except AttemptBudgetExhausted:
                    # No attempt left to charge: this candidate and the rest are skipped.
                    return None
                except QuotaExhausted as error:
                    retry_after = error.retry_after
                    if retry_after > QUOTA_WAIT_LIMIT_SECONDS:
                        if out_of_quota is None:
                            out_of_quota = error
                            quota_ended.set()
                        return None
                    # The slot has been released, and an invalid zero delay must not spin.
                    await _wait_for_either(quota_ended, stopper, retry_after if retry_after > 0 else 0.1)
                else:
                    if not reply:
                        return None
                    question = parse_question(
                        reply, memory.content, memory.metadata or {}, names=names, banned=banned, cjk_language=cjk,
                        extra_text=background,
                    )
                    rejected += 1
                    if question is not None or rejected > 1:
                        return question
            return None

        while candidates and len(accepted_questions) < count and writing_allowed():
            size = min(MAX_MODEL_CALLS, count - len(accepted_questions))
            batch, candidates = candidates[:size], candidates[size:]
            tasks = [asyncio.create_task(one(memory)) for memory in batch]
            try:
                for finished in asyncio.as_completed(tasks):
                    question = await finished
                    if stopper is not None and stopper.is_set():
                        return
                    if question is None:
                        continue
                    text = normalise_quiz_text(question.question)
                    answer = normalise_quiz_text(question.options[question.answer])
                    # Near-duplicates (same question reworded) are dropped without another model call.
                    if (
                        text not in accepted_questions and answer not in answers
                        and not any(similarity(text, earlier) >= limits.similarity_threshold for earlier in accepted_questions)
                    ):
                        accepted_questions[text] = question.question
                        answers.add(answer)
                        yield question
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                # Drain the batch on failure or when the consumer stops reading.
                for result in await asyncio.gather(*tasks, return_exceptions=True):
                    if isinstance(result, Exception):
                        # A sibling reply may have failed while the batch was closing.
                        self.logger.error("A quiz candidate failed", exception=result, exc_info=True)
        if out_of_quota is not None:
            raise out_of_quota

    @staticmethod
    async def _sample_memories(
        store: Any, guild: discord.Guild, limit: int, channel_id: str | None, since: float | None, member_id: int | None,
    ) -> list[Any]:
        """Random memories, only those ``member_id`` took part in when given."""
        extra = {"user_id": str(member_id)} if member_id is not None else {}
        return await store.sample_memories(str(guild.id), limit, channel_id=channel_id, since=since, **extra)

    @staticmethod
    async def _topic_memories(
        store: Any, guild: discord.Guild, topic: str, limit: int, channel_id: str | None, since: float | None,
        member_id: int | None,
    ) -> list[Any]:
        """Memories that match ``topic`` (vector plus keyword search); none when the store cannot search."""
        search = getattr(store, "search", None)
        if search is None:
            return []
        found = await search(
            vector_query=topic, keyword_query=topic, user_id=str(member_id) if member_id is not None else None,
            channel_id=channel_id, guild_id=str(guild.id), vector_k=limit, keyword_k=limit,
        )
        if since is not None:
            found = [memory for memory in found if float((memory.metadata or {}).get("start_timestamp") or 0) >= since]
        return list(found)[:limit]

    async def _quiz_knowledge(self, guild: discord.Guild, candidates: list[Any], limit: int) -> QuizKnowledge:
        """The server note and the notes of the candidates' channels, for the question writer's background.

        Candidates were already filtered with ``_may_show``, so every channel here may be shown. A
        missing provider or a failed read means no background; the quiz is still playable.
        """
        provider = getattr(getattr(getattr(self.bot, "orchestrator", None), "context_manager", None), "knowledge_provider", None)
        if provider is None or limit <= 0:
            return QuizKnowledge()
        channel_ids = sorted({str((memory.metadata or {}).get("channel_id") or "") for memory in candidates} - {""})
        try:
            results = await asyncio.gather(*(provider.get(str(guild.id), channel_id) for channel_id in channel_ids))
        except Exception:
            # Background is optional context; log it and write questions from the memories alone.
            self.logger.exception("Could not read the server and channel notes for the quiz", exc_info=True)
            return QuizKnowledge()
        guild_note = next((found.guild_knowledge for found in results if found.guild_knowledge), "")
        channels = {channel_id: found.channel_knowledge for channel_id, found in zip(channel_ids, results) if found.channel_knowledge}
        return QuizKnowledge(guild=guild_note or "", channels=channels)

    def _quiz_language(self, guild_id: int) -> tuple[str, bool]:
        """The language the questions are written in (default Traditional Chinese) and whether it is CJK."""
        get_lang = getattr(getattr(self, "lang_manager", None), "get_server_lang", None)
        try:
            code = get_lang(str(guild_id)) if get_lang else "zh_TW"
        except Exception:
            self.logger.exception("Could not read the server language", exc_info=True)
            code = "zh_TW"
        code = code if code in _QUIZ_LANGUAGES else "zh_TW"
        return _QUIZ_LANGUAGES[code], code != "en_US"

    def _hidden_ids(self, guild: discord.Guild) -> set[int] | None:
        """Opted-out member IDs read without creating the database; None (treat everyone as hidden) on failure."""
        try:
            hidden = self.store.read_optouts(int(guild.id))
            return {int(user_id) for user_id in hidden}
        except Exception:
            self.logger.exception("Could not read the leaderboard opt-outs", exc_info=True)
            return None

    def _quiz_member_names(self, guild: discord.Guild) -> tuple[dict[str, str], list[str]]:
        """Real, visible members' names (normalised -> shown) and hidden members' names that must not appear.

        Without a readable opt-out list no names are offered at all.
        """
        hidden = self._hidden_ids(guild)
        if hidden is None:
            return {}, []
        names: dict[str, str] = {}
        banned: list[str] = []
        for member in getattr(guild, "members", None) or []:
            labels = {
                str(label) for label in (
                    getattr(member, "display_name", None), getattr(member, "global_name", None), getattr(member, "name", None),
                ) if label
            }
            if member.id in hidden:
                banned.extend(normalise_quiz_text(label) for label in labels if len(label) >= 2)
                banned.extend((f"<@{member.id}>", f"<@!{member.id}>"))
            elif not getattr(member, "bot", False):
                display = str(getattr(member, "display_name", None) or next(iter(labels), ""))
                # Short names match too many memories by accident.
                if len(display) >= 2:
                    names[normalise_quiz_text(display)] = display[:40]
        return names, banned

    @staticmethod
    def _may_show(guild: discord.Guild, channel_id: Any, here: int | None) -> bool:
        """Whether a memory from ``channel_id`` may be shown in channel ``here``."""
        try:
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            return False
        if here is not None and channel_id == here:
            return True
        return audience_can_read(guild.get_channel_or_thread(channel_id))

    # ------------------------------------------------------------ layout
    def question_embed(self, guild_id: int, number: int, total: int, question: QuizQuestion) -> discord.Embed:
        """Render a question with a Discord-native countdown."""
        countdown = self._t(guild_id, "question_countdown", time=f"<t:{int(self._now() + self.answer_seconds)}:R>")
        options = "\n".join(f"**{LETTERS[i]}.** {option}" for i, option in enumerate(question.options))
        embed = discord.Embed(
            title=self._t(guild_id, "question_title", number=number, total=total),
            description=f"{question.question}\n\n{options}\n\n{countdown}",
        )
        embed.set_footer(text=self._t(guild_id, "question_footer", seconds=int(self.answer_seconds)))
        return embed

    def answer_embed(
        self, guild: discord.Guild, number: int, total: int, quiz_round: QuizRound, scoreboard: QuizScoreboard,
        *, interrupted: bool = False,
    ) -> discord.Embed:
        """Reveal the correct answer and show the current standings."""
        question = quiz_round.question
        if interrupted:
            correct = {}
        else:
            correct = quiz_round.awarded if quiz_round.awarded is not None else quiz_round.points()
        options = "\n".join(
            f"{'✅' if i == question.answer else '▫️'} **{LETTERS[i]}.** {option}" for i, option in enumerate(question.options)
        )
        embed = discord.Embed(
            title=self._t(guild.id, "question_title", number=number, total=total),
            description=f"{question.question}\n\n{options}",
        )
        result = (
            self._t(
                guild.id, "correct_rate", count=len(correct), answered=len(quiz_round.answers),
                rate=quiz_round.accuracy(),
            )
            if correct
            else self._t(guild.id, "nobody_correct")
        )
        if interrupted:
            result = self._t(guild.id, "round_stopped")
        embed.add_field(name=self._t(guild.id, "result"), value=result, inline=False)
        source = self.source_text(guild.id, question)
        if source:
            embed.add_field(name=self._t(guild.id, "source"), value=source[:1024], inline=False)
        votes = self.votes_text(guild, quiz_round, interrupted)
        if votes:
            embed.add_field(name=self._t(guild.id, "votes"), value=votes, inline=False)
        standings = self.standings_text(scoreboard)
        if standings:
            embed.add_field(name=self._t(guild.id, "standings"), value=standings, inline=False)
        return embed

    def votes_text(self, guild: discord.Guild, quiz_round: QuizRound, interrupted: bool = False) -> str:
        """Who picked each option; opted-out members (or everyone, when the list cannot be read) are only counted."""
        if interrupted or not quiz_round.answers:
            return ""
        hidden = self._hidden_ids(guild)
        lines = []
        for index in range(OPTION_COUNT):
            people = sorted(user for user, (option, _) in quiz_round.answers.items() if option == index)
            if not people:
                continue
            shown = [f"<@{user}>" for user in people if hidden is not None and user not in hidden]
            anonymous = len(people) - len(shown)
            if anonymous:
                shown.append(self._t(guild.id, "votes_anonymous", count=anonymous))
            lines.append(f"{'✅' if index == quiz_round.question.answer else '▫️'} **{LETTERS[index]}.** " + " ".join(shown))
        return "\n".join(lines)[:1024]

    def _initial_players(self, guild: discord.Guild, channel: Any, session: QuizSession | None) -> frozenset[int]:
        """People expected in the first round: the host and the humans in the game thread (two or more, else nobody)."""
        if session is None or not (isinstance(channel, discord.Thread) or getattr(channel, "type", None) in THREAD_TYPES):
            return frozenset()
        players = {session.host_id}
        for member in getattr(channel, "members", None) or []:
            known = guild.get_member(member.id) if hasattr(guild, "get_member") else None
            if known is not None and not known.bot:
                players.add(member.id)
        return frozenset(players) if len(players) >= 2 else frozenset()

    def source_text(self, guild_id: int, question: QuizQuestion) -> str:
        """Format the source channel, date, and link when present."""
        parts = []
        if question.channel_id:
            parts.append(f"<#{question.channel_id}>")
        if question.timestamp:
            parts.append(f"<t:{int(question.timestamp)}:D>")
        if question.jump_url:
            parts.append(f"[{self._t(guild_id, 'source_link')}]({question.jump_url})")
        return " · ".join(parts)

    @staticmethod
    def standings_text(scoreboard: QuizScoreboard) -> str:
        """Format the top five players and their points."""
        medals = ["🥇", "🥈", "🥉"]
        return "\n".join(
            f"{medals[i] if i < len(medals) else f'`#{i + 1}`'} <@{user_id}> · {points:,}"
            + (f" 🔥{scoreboard.streaks[user_id]}" if scoreboard.streaks.get(user_id, 0) >= 2 else "")
            for i, (user_id, points) in enumerate(scoreboard.standings())
        )

    async def run_quiz(
        self, channel: Any, guild: discord.Guild, questions: QuestionFeed | list[QuizQuestion], *,
        here: int | None = None, session: QuizSession | None = None, replay: QuizAgainView | None = None,
    ) -> QuizScoreboard:
        """Play questions from a feed or a list and save scores from completed rounds.

        Args:
            channel: Channel or thread where questions are posted.
            guild: Server the quiz belongs to.
            questions: Feed owned by this quiz, or prewritten questions to play.
            here: Channel whose memories may be shown in the playing channel.
            session: Host and stop signal for a hosted quiz.
            replay: Button to include on the final results once a question has been posted.

        Returns:
            The scoreboard for this quiz.
        """
        feed = questions if isinstance(questions, QuestionFeed) else QuestionFeed(questions)
        requested = feed.target
        stop = session.stopped if session is not None else None
        origin_id = channel.id if here is None else here
        scoreboard = QuizScoreboard()
        participants: set[int] = set()
        last_answerers: set[int] = set()
        first_round_players = self._initial_players(guild, channel, session)
        quiet = discord.AllowedMentions.none()
        try:
            while (question := await feed.next(stop)) is not None:
                if stop is not None and stop.is_set():
                    break
                if not self._may_show(guild, question.channel_id, origin_id):
                    # A channel's audience may have changed since this question was written.
                    feed.target -= 1
                    continue
                number = feed.played + 1
                # Whoever played the last round is awaited; the first round awaits the people in the thread.
                expected = last_answerers or participants or first_round_players
                quiz_round = QuizRound(question=question, started_at=self._now(), expected_players=frozenset(expected))
                view = QuizView(self, guild.id, quiz_round, session)
                try:
                    message = await channel.send(
                        embed=self.question_embed(guild.id, number, feed.target, question),
                        view=view, allowed_mentions=quiet,
                    )
                    feed.played = number
                    quiz_round.started_at = self._now()
                    await _wait_for_either(quiz_round.advance, stop, self.answer_seconds)
                finally:
                    view.stop()
                # A normal early close recorded before a Stop still earns points.
                interrupted = stop is not None and stop.is_set() and not quiz_round.advance.is_set()
                if interrupted:
                    await feed.close()
                else:
                    scoreboard.record(quiz_round)
                    participants.update(quiz_round.answers)
                    last_answerers = set(quiz_round.answers)
                await message.edit(
                    embed=self.answer_embed(guild, number, feed.target, quiz_round, scoreboard, interrupted=interrupted),
                    view=None, allowed_mentions=quiet,
                )
                if interrupted:
                    break
                if number < feed.target:
                    await _wait_for_stop(stop, self.pause_seconds)
        finally:
            await feed.close()
            if scoreboard.totals:
                # Only quizzes everyone could read count towards the public weekly ranking.
                public = audience_can_read(channel)
                self.store.add_game_scores(guild.id, "quiz", scoreboard.totals, self._now(), public=public)

        await self._send_quiz_results(channel, guild.id, feed, requested, scoreboard, session, replay)
        return scoreboard

    async def _send_quiz_results(
        self, channel: Any, guild_id: int, feed: QuestionFeed, requested: int, scoreboard: QuizScoreboard,
        session: QuizSession | None, replay: QuizAgainView | None,
    ) -> None:
        """Report the quiz outcome, with an optional replay after visible play."""
        quota_text = None
        if isinstance(feed.error, QuotaExhausted):
            quota_text = self._quota_text(guild_id, feed.error)
        elif feed.error is not None:
            raise feed.error

        quiet = discord.AllowedMentions.none()
        stopper_id = session.stopped_by if session is not None else None
        if feed.played == 0 and stopper_id is None:
            await channel.send((quota_text or self._t(guild_id, "no_memories"))[:2000], allowed_mentions=quiet)
            return

        title = (
            self._t(guild_id, "stopped_title")
            if stopper_id is not None else self._t(guild_id, "final_title")
        )
        notes = [self.standings_text(scoreboard) or self._t(guild_id, "final_none")]
        if stopper_id is not None:  # embed titles do not render mentions, descriptions do
            notes.insert(0, self._t(guild_id, "stopped_by", user=f"<@{stopper_id}>"))
        mvp = scoreboard.mvp() if stopper_id is None else None
        if mvp is not None:
            notes.append(self._t(
                guild_id, "mvp_line", user=f"<@{mvp}>", points=f"{scoreboard.totals[mvp]:,}",
                correct=scoreboard.correct.get(mvp, 0), streak=scoreboard.best_streaks.get(mvp, 0),
            ))
        if quota_text:
            notes.append(quota_text)
        if stopper_id is None and feed.played < requested:
            notes.append(self._t(guild_id, "final_short", count=feed.played, total=requested))
        final = discord.Embed(title=title, description="\n\n".join(notes)[:4096])
        await self._post_final(channel, final, replay if feed.played else None)

    async def _post_final(self, channel: Any, embed: discord.Embed, replay: QuizAgainView | None) -> None:
        """Post a game's final embed, with the play-again button when there is one."""
        quiet = discord.AllowedMentions.none()
        if replay is None:
            await channel.send(embed=embed, allowed_mentions=quiet)
            return
        self._quiz_replays.add(replay)
        try:
            replay.message = await channel.send(embed=embed, view=replay, allowed_mentions=quiet)
        except BaseException:
            # Never retain a view if sending its message failed or was cancelled.
            replay.close()
            raise

    def _may_control_quiz(self, interaction: discord.Interaction, session: QuizSession) -> bool:
        """Check whether a user may skip or stop the quiz in this channel."""
        user = interaction.user
        if user.id == session.host_id:
            return True
        try:
            permissions = interaction.channel.permissions_for(user)
            return any(getattr(permissions, name, False) for name in QUIZ_CONTROL_PERMISSIONS)
        except Exception:
            # A failed permission check cannot authorize someone other than the host.
            self.logger.exception("Could not check quiz control permissions", exc_info=True)
            return False

    async def _request_quiz_stop(
        self, interaction: discord.Interaction, session: QuizSession | None, *, confirm: bool = False,
    ) -> None:
        """Stop a running game for its host or a moderator with permission in this channel."""
        if session is None:
            await interaction.response.send_message(self._t(interaction.guild_id, "stop_none"), ephemeral=True)
            return
        if not self._may_control_quiz(interaction, session):
            await interaction.response.send_message(
                self._game_text(interaction.guild_id, "stop_not_allowed", session.game), ephemeral=True,
            )
            return
        session.request_stop(interaction.user.id)
        if confirm:
            await interaction.response.send_message(
                self._game_text(interaction.guild_id, "stop_requested", session.game), ephemeral=True,
            )
        else:
            await interaction.response.defer()

    def _game_text(self, guild_id: Any, key: str, game: str, **kwargs: Any) -> str:
        """A text about a game: the quiz has its own wording, the other games share ``<key>_game``."""
        if game == "quiz":
            return self._t(guild_id, key, **kwargs)
        return self._t(guild_id, f"{key}_game", game=self._t(guild_id, f"name_{game}"), **kwargs)

    def _game_permission_problem(self, guild: discord.Guild, channel: Any, game: str) -> str | None:
        """The text naming the permissions the bot lacks to run ``game`` in ``channel``, or None."""
        in_thread = isinstance(channel, discord.Thread) or getattr(channel, "type", None) in THREAD_TYPES
        send = "send_messages_in_threads" if in_thread else "send_messages"
        missing = self._missing_quiz_permissions(guild, channel, ("view_channel", send, "embed_links"))
        if not missing:
            return None
        return self._game_text(guild.id, "missing_permissions", game, permissions=missing)[:2000]

    def _missing_quiz_permissions(self, guild: discord.Guild, channel: Any, required: tuple[str, ...]) -> str:
        """List missing bot permissions by their localized display names."""
        member = getattr(guild, "me", None)
        if member is None:
            return ""
        try:
            permissions = channel.permissions_for(member)
        except Exception:
            # Report which permissions need checking when Discord cannot resolve them.
            self.logger.exception("Could not check the bot's quiz permissions", exc_info=True)
            permissions = None
        return ", ".join(self._t(guild.id, f"perm_{name}") for name in required if not getattr(permissions, name, False))

    async def _quiz_channel(self, guild: discord.Guild, origin: Any, host: discord.Member, game: str = "quiz") -> Any:
        """Create a public game thread or explain why play will stay in the origin."""
        if isinstance(origin, discord.Thread) or getattr(origin, "type", None) in THREAD_TYPES:
            return origin

        note = self._game_text(guild.id, "thread_failed", game)
        if isinstance(origin, discord.TextChannel):
            missing = self._missing_quiz_permissions(guild, origin, ("create_public_threads", "send_messages_in_threads"))
            if missing:
                note = self._game_text(guild.id, "thread_no_permission", game, permissions=missing)
            else:
                # Neutralize any mention-like syntax in the host's display name.
                name = discord.utils.escape_mentions(host.display_name.replace("<", "‹"))
                try:
                    thread = await origin.create_thread(
                        name=self._game_text(guild.id, "thread_name", game, user=name)[:100],
                        auto_archive_duration=60, type=discord.ChannelType.public_thread,
                    )
                except discord.HTTPException:
                    # Play in the origin if Discord rejects thread creation.
                    self.logger.exception("Could not create a game thread", exc_info=True)
                else:
                    if thread.id not in self.limits.running:
                        return thread
        await origin.send(note[:2000], allowed_mentions=discord.AllowedMentions.none())
        return origin

    async def _reuse_thread(
        self, guild: discord.Guild, origin: Any, thread: Any, host: discord.Member, session: QuizSession,
    ) -> Any | None:
        """Reserve the thread a finished game was played in so a replay continues there.

        An archived thread is reopened (this needs ``manage_threads``). When the thread cannot be
        used (deleted, locked, busy, unreadable for the host, or the bot cannot post or reopen it)
        the origin is told why and None is returned, so the caller opens a new thread instead.
        """
        if thread is None or thread.id == origin.id or session.stopped.is_set():
            return None
        problem = None
        thread_id = thread.id
        find = getattr(guild, "get_channel_or_thread", None)
        if find is not None:
            # The saved object may be stale: use the current one, and treat a deleted thread as gone.
            thread = find(thread_id)
        if thread is None:
            problem = "deleted"
        elif not (isinstance(thread, discord.Thread) or getattr(thread, "type", None) in THREAD_TYPES):
            problem = "not a thread"
        elif thread.id in self.limits.running:
            problem = "busy"
        elif not can_read(thread, host):
            problem = "host cannot read it"
        elif self._missing_quiz_permissions(guild, thread, ("view_channel", "send_messages_in_threads", "embed_links")):
            problem = "missing bot permissions"
        elif getattr(thread, "locked", False) and not self._can_manage_thread(guild, thread):
            problem = "locked"
        if problem is None:
            # Reserved before anything is awaited, so a second replay cannot take it too.
            self.limits.running.add(thread.id)
            self._quizzes[thread.id] = session
            session.thread_id = thread.id
            if getattr(thread, "archived", False):
                try:
                    await thread.edit(archived=False)
                except discord.HTTPException:
                    # Without manage_threads the bot cannot reopen it; play somewhere else.
                    self.logger.exception("Could not reopen the game thread", exc_info=True)
                    self.limits.running.discard(thread.id)
                    if self._quizzes.get(thread.id) is session:
                        del self._quizzes[thread.id]
                    session.thread_id = None
                    problem = "cannot reopen"
        if problem is None:
            return thread
        self.logger.warning("A game replay cannot reuse its thread: %s", problem)
        await origin.send(
            self._t(guild.id, "replay_thread_unavailable")[:2000], allowed_mentions=discord.AllowedMentions.none(),
        )
        return None

    def _can_manage_thread(self, guild: discord.Guild, thread: Any) -> bool:
        """Whether the bot may edit a locked thread."""
        member = getattr(guild, "me", None)
        try:
            return member is not None and bool(thread.permissions_for(member).manage_threads)
        except Exception:
            # An unknown permission set cannot be relied on.
            self.logger.exception("Could not check the bot's thread permissions", exc_info=True)
            return False

    async def _enter_game_channel(
        self, guild: discord.Guild, channel: Any, host: discord.Member, session: QuizSession, into: Any = None,
    ) -> Any:
        """Move a game into its own thread (when it can open one) and return where it plays.

        The thread is reserved and recorded on ``session`` before anything is posted in it, so
        ``_leave_game_channel`` frees it even when that post fails. ``into`` is a thread already
        reserved by ``_reuse_thread``; the game plays there and no new thread is opened.
        """
        playing = channel
        if into is not None:
            playing = into
        elif not session.stopped.is_set():
            playing = await self._quiz_channel(guild, channel, host, session.game)
        if playing.id != channel.id and into is None:
            self.limits.running.add(playing.id)
            self._quizzes[playing.id] = session
            session.thread_id = playing.id
            key = "thread_intro" if session.game == "quiz" else f"thread_intro_{session.game}"
            await playing.send(self._t(guild.id, key)[:2000], allowed_mentions=discord.AllowedMentions.none())
        return playing

    def _leave_game_channel(self, channel: Any, session: QuizSession) -> None:
        """Free the game's thread and origin once it is over (the host is released by the caller)."""
        if session.thread_id is not None:
            self.limits.running.discard(session.thread_id)
            if self._quizzes.get(session.thread_id) is session:
                del self._quizzes[session.thread_id]
        if self._quizzes.get(channel.id) is session:
            del self._quizzes[channel.id]

    async def _notify_quiz_forbidden(self, guild_id: int, origin: Any, host: discord.Member, game: str = "quiz") -> None:
        """Explain a lost permission in the origin, or privately if it is inaccessible."""
        text = self._game_text(guild_id, "forbidden_midgame", game)[:2000]
        quiet = discord.AllowedMentions.none()
        try:
            await origin.send(text, allowed_mentions=quiet)
        except discord.HTTPException:
            # The origin is inaccessible, so try contacting the host directly.
            self.logger.exception("Could not notify the game origin about lost permissions", exc_info=True)
            try:
                await host.send(text, allowed_mentions=quiet)
            except discord.HTTPException:
                # Claims still have to be released when the host cannot receive DMs.
                self.logger.exception("Could not notify the game host about lost permissions", exc_info=True)

    async def _play_quiz(
        self, guild: discord.Guild, channel: Any, host: discord.Member, rounds: int, days: int | None,
        this_channel: bool, announce: Callable[..., Awaitable[Any]], into: Any = None, topic: str = "",
        member_id: int | None = None,
    ) -> None:
        """Run an admitted quiz and release both channel claims when it ends."""
        quiet = discord.AllowedMentions.none()
        playing = channel
        session: QuizSession | None = None
        try:
            session = self._quizzes[channel.id]
            await announce(self._t(guild.id, "preparing", user=host.mention, rounds=rounds), allowed_mentions=quiet)
            playing = await self._enter_game_channel(guild, channel, host, session, into)
            since = self._now() - days * 86400 if days else None
            stream = self.question_stream(
                guild, rounds, str(channel.id) if this_channel else None, since, here=channel.id, host_id=host.id,
                stopper=session.stopped, topic=topic, member_id=member_id,
            )
            replay = QuizAgainView(
                self, guild, channel, rounds, days, this_channel, play_in=playing if playing.id != channel.id else None,
                topic=topic, member_id=member_id,
            )
            await self.run_quiz(
                playing, guild, QuestionFeed(stream, target=rounds), here=channel.id, session=session, replay=replay,
            )
        except discord.Forbidden:
            # Report the permission loss in user-facing terms without exposing Discord's error.
            self.logger.exception("Discord refused a quiz operation", exc_info=True)
            await self._notify_quiz_forbidden(guild.id, channel, host)
        except Exception as error:
            # Let other games proceed and tell the players the quiz could not continue.
            self.logger.exception("The quiz failed", exc_info=True)
            await func.report_error(error, "games: quiz")
            try:
                await playing.send(self._t(guild.id, "failed")[:2000], allowed_mentions=quiet)
            except discord.HTTPException:
                # A deleted or inaccessible channel cannot receive the failure notice.
                self.logger.exception("Could not send the quiz failure notice", exc_info=True)
        finally:
            if session is not None:
                self._leave_game_channel(channel, session)
            self._release_at(channel.id, host.id)
