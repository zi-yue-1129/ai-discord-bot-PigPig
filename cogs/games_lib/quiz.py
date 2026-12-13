"""The server quiz: questions made from episodic memories, and how answers are scored.

Each question comes from one memory, so its answer can be shown with a source (channel, day
and a link to the original messages). A question is only used when its correct option really
appears in that memory, which keeps the model from making facts up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Mapping, Optional, Sequence

import math
import random

from addons.logging import get_logger
from llm.memory.privacy import fragment_user_ids

OPTION_COUNT = 4
ANSWER_SECONDS = 20
MAX_QUIZ_ROUNDS = 30
# Shared by quiz batches and the bot-wide limit on all game model attempts.
MAX_MODEL_CALLS = 3
LOOKAHEAD = 3
QUOTA_WAIT_LIMIT_SECONDS = 60
# Points for a correct answer: the base plus a bonus that shrinks to 0 at the deadline.
BASE_POINTS = 500
SPEED_POINTS = 500
# Each earlier consecutive correct answer adds this much, up to STREAK_CAP answers' worth.
STREAK_POINTS = 100
STREAK_CAP = 3

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_SPACES_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_NUMBER_RE = re.compile(r"^[\d.,:%/+\-]+$")
# Questions that ask for a person; only these may have invented wrong options swapped for real members.
_PERSON_QUESTION_RE = re.compile(r"誰|谁|哪位|哪個人|哪个人|だれ|誰が|どなた|\bwho(?:m|se)?\b", re.IGNORECASE)
_LOGGER = logging.getLogger(__name__)
_CONFIG_LOGGER = get_logger(server_id="Bot", source=__name__)


class AttemptBudgetExhausted(Exception):
    """A quiz has used every model attempt it may charge to its host."""


@dataclass(frozen=True)
class QuizLimits:
    """Owner-set quiz tuning, read from ``community.quiz`` in base.yaml (bad values use the defaults).

    Attributes:
        similarity_threshold: Questions at least this similar (0-1, character bigrams) to an earlier one are dropped.
        candidate_ratio: Memories sampled per question wanted (more choice, one model call at most per memory).
        max_call_ratio: Most model attempts (fallback models included) per question wanted; keeps a 30-question quiz inside the chat quota.
        background_chars: Most characters of server/channel background shown to the writer per question (0: none).
    """

    similarity_threshold: float = 0.6
    candidate_ratio: int = 3
    max_call_ratio: float = 3.0
    background_chars: int = 1500

    @classmethod
    def from_config(cls, config: Optional[Mapping[str, Any]]) -> "QuizLimits":
        config = config or {}
        defaults = cls()

        def number(key: str, default: float, low: float, high: float) -> float:
            value = config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                _CONFIG_LOGGER.warning(f"quiz setting {key!r} is not a number ({value!r}), using {default}")
                return default
            return min(max(float(value), low), high)

        return cls(
            similarity_threshold=number("similarity_threshold", defaults.similarity_threshold, 0.2, 1.0),
            candidate_ratio=int(number("candidate_ratio", defaults.candidate_ratio, 1, 10)),
            max_call_ratio=number("max_call_ratio", defaults.max_call_ratio, 1.0, 5.0),
            background_chars=int(number("background_chars", defaults.background_chars, 0, 4000)),
        )


def bigrams(text: str) -> set[str]:
    """Character bigrams of the normalised text (the text itself when it is a single character)."""
    text = normalise_quiz_text(text)
    return {text[i:i + 2] for i in range(len(text) - 1)} or ({text} if text else set())


def similarity(first: str, second: str) -> float:
    """Overlap (0-1) of two texts' character bigrams; cheap, language independent, no model call."""
    a, b = bigrams(first), bigrams(second)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


@dataclass(frozen=True)
class QuizQuestion:
    """One multiple-choice question and where it came from.

    Attributes:
        question: The question text.
        options: Exactly ``OPTION_COUNT`` distinct options.
        answer: Index of the correct option.
        channel_id: Channel of the memory the question was made from.
        timestamp: When that conversation started (UNIX time), if known.
        jump_url: Link to the original messages, if known.
    """

    question: str
    options: Sequence[str]
    answer: int
    channel_id: Optional[str] = None
    timestamp: Optional[float] = None
    jump_url: Optional[str] = None


MAX_TOPIC_LENGTH = 100


def clean_topic(text: Any, limit: int = MAX_TOPIC_LENGTH) -> str:
    """A host-supplied topic as one short plain line: no control characters, mentions or markup, at most ``limit`` characters."""
    text = re.sub(r"<[@#!&][^>]*>|[\x00-\x1f\x7f`<>]", " ", str(text or ""))
    return " ".join(text.split())[:limit].strip()


def normalise_quiz_text(text: str) -> str:
    """Return the case- and whitespace-insensitive comparison form."""
    return _SPACES_RE.sub("", str(text)).casefold()


def _reject(reason: str, reply: str) -> None:
    """Log why a model reply was not used as a question (so failing quizzes can be diagnosed) and return None."""
    _LOGGER.warning("Quiz question rejected: %s | reply: %s", reason, _SPACES_RE.sub(" ", str(reply or ""))[:300])


def parse_question(
    reply: str,
    memory_text: str,
    metadata: Mapping[str, Any],
    *,
    names: Optional[Mapping[str, str]] = None,
    banned: Sequence[str] = (),
    cjk_language: bool = False,
    extra_text: str = "",
) -> Optional[QuizQuestion]:
    """Builds a question from the model's JSON reply; None when it is malformed or not grounded.

    The reply must hold ``question``, ``options`` (4 distinct, non-empty) and ``answer`` (0-3).
    The correct option must appear in ``memory_text``. Every wrong option must also be real: it
    appears in the memory, is the name of a real member (``names`` maps normalised -> shown name),
    or is a number when the answer is one. When the answer is a member's name, a made-up wrong
    option is replaced by another real member instead of dropping the question.

    Args:
        names: Real, non-hidden members' names, keyed by ``normalise_quiz_text``.
        banned: Names (normalised) of hidden members that must appear in neither question nor options.
        cjk_language: Whether the quiz language is Chinese or Japanese (the question must then contain such text).
        extra_text: Background the writer was shown besides the memory; wrong options may be copied from it,
            but the correct option still has to come from ``memory_text``.
    """
    names = names or {}
    match = _JSON_RE.search(reply or "")
    if not match:
        return _reject("no JSON object in reply", reply)
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return _reject("invalid JSON", reply)
    if not isinstance(data, dict):
        return _reject("JSON is not an object", reply)
    question = str(data.get("question") or "").strip()
    options = data.get("options")
    answer = data.get("answer")
    if not question or not isinstance(options, list) or len(options) != OPTION_COUNT:
        return _reject("missing question or not exactly 4 options", reply)
    options = [str(option).strip()[:80] for option in options]
    if any(not option for option in options) or len({normalise_quiz_text(o) for o in options}) != OPTION_COUNT:
        return _reject("empty or duplicate options", reply)
    if not isinstance(answer, int) or isinstance(answer, bool) or not 0 <= answer < OPTION_COUNT:
        return _reject("answer index invalid", reply)
    memory = normalise_quiz_text(memory_text)
    known_text = memory + normalise_quiz_text(extra_text)
    correct = normalise_quiz_text(options[answer])
    if correct not in memory:
        return _reject("correct option not found in memory", reply)
    if cjk_language and not _CJK_RE.search(question):
        return _reject("question not in the quiz language", reply)
    numeric = bool(_NUMBER_RE.match(correct))
    pool = [name for key, name in names.items() if key != correct and key not in {normalise_quiz_text(o) for o in options}]
    random.shuffle(pool)
    for index, option in enumerate(options):
        key = normalise_quiz_text(option)
        if index == answer or key in known_text or key in names or (numeric and _NUMBER_RE.match(key)):
            continue
        if correct in names and pool and _PERSON_QUESTION_RE.search(question):
            options[index] = pool.pop()
            continue
        return _reject("wrong option not found in memory, background or members", reply)
    if banned:
        shown = normalise_quiz_text(question) + "\n" + "\n".join(normalise_quiz_text(o) for o in options)
        if any(name and name in shown for name in banned):
            return _reject("mentions a hidden member", reply)
    if len({normalise_quiz_text(o) for o in options}) != OPTION_COUNT:
        return None
    timestamp = metadata.get("start_timestamp") or metadata.get("timestamp")
    try:
        timestamp = float(timestamp) if timestamp is not None else None
    except (TypeError, ValueError):
        timestamp = None
    return QuizQuestion(
        question=question[:300],
        options=options,
        answer=answer,
        channel_id=str(metadata["channel_id"]) if metadata.get("channel_id") else None,
        timestamp=timestamp,
        jump_url=metadata.get("jump_url") or None,
    )


def usable_memory(metadata: Mapping[str, Any], content: str, hidden: Sequence[int]) -> bool:
    """Whether a memory has enough text and contains no opted-out participants."""
    if len((content or "").strip()) < 20:
        return False
    return fragment_user_ids(metadata).isdisjoint(hidden)


def points_for(elapsed: float, seconds: float = ANSWER_SECONDS) -> int:
    """Points for a correct answer given after ``elapsed`` seconds."""
    left = max(0.0, min(1.0, 1 - elapsed / seconds))
    return BASE_POINTS + round(SPEED_POINTS * left)


def streak_bonus(streak: int) -> int:
    """Extra points for a correct answer after ``streak`` consecutive correct ones."""
    return STREAK_POINTS * min(max(streak, 0), STREAK_CAP)


@dataclass
class QuizRound:
    """Answers to one question: each player's first answer counts.

    Attributes:
        expected_players: Players expected to answer (those of the last round, else earlier ones, else the
            people in the thread); once all have answered the round ends and is scored at once.
        closed: Set when the round can end before its deadline.
        awarded: Points given for this round once the scoreboard has recorded it.
    """

    question: QuizQuestion
    started_at: float
    answers: Dict[int, tuple] = field(default_factory=dict)
    expected_players: frozenset[int] = field(default_factory=frozenset)
    advance: asyncio.Event = field(default_factory=asyncio.Event)
    awarded: Optional[Dict[int, int]] = None

    def answer(self, user_id: int, option: int, now: float) -> bool:
        """Record a player's first answer while the round is open."""
        if self.advance.is_set() or user_id in self.answers:
            return False
        self.answers[user_id] = (option, now - self.started_at)
        # Late joiners can answer while the round is open, but do not hold up the round.
        if self.expected_players and self.expected_players.issubset(self.answers):
            self.advance.set()
        return True

    def points(self, streaks: Optional[Mapping[int, int]] = None) -> Dict[int, int]:
        """Points earned this round, for the players who answered correctly.

        ``streaks`` holds each player's consecutive correct answers before this round.
        """
        streaks = streaks or {}
        return {
            user_id: points_for(elapsed) + streak_bonus(streaks.get(user_id, 0))
            for user_id, (option, elapsed) in self.answers.items()
            if option == self.question.answer
        }

    def accuracy(self) -> Optional[int]:
        """Percentage of the players who answered that were right; None when nobody answered."""
        if not self.answers:
            return None
        right = sum(1 for option, _ in self.answers.values() if option == self.question.answer)
        return round(100 * right / len(self.answers))


@dataclass
class QuizScoreboard:
    """Running totals, streaks and accuracy across a game."""

    totals: Dict[int, int] = field(default_factory=dict)
    streaks: Dict[int, int] = field(default_factory=dict)
    best_streaks: Dict[int, int] = field(default_factory=dict)
    correct: Dict[int, int] = field(default_factory=dict)
    players: set = field(default_factory=set)

    def add(self, points: Mapping[int, int]) -> None:
        for user_id, value in points.items():
            self.totals[user_id] = self.totals.get(user_id, 0) + value

    def record(self, quiz_round: QuizRound) -> Dict[int, int]:
        """Scores a finished round with streak bonuses and updates every player's streak."""
        points = quiz_round.points(self.streaks)
        quiz_round.awarded = points
        self.add(points)
        self.players.update(quiz_round.answers)
        for user_id in self.players:
            if user_id in points:
                streak = self.streaks.get(user_id, 0) + 1
                self.streaks[user_id] = streak
                self.best_streaks[user_id] = max(self.best_streaks.get(user_id, 0), streak)
                self.correct[user_id] = self.correct.get(user_id, 0) + 1
            else:
                self.streaks[user_id] = 0
        return points

    def standings(self, limit: int = 5) -> List[tuple]:
        return sorted(self.totals.items(), key=lambda item: (-item[1], item[0]))[:limit]

    def mvp(self) -> Optional[int]:
        """The player with the most points (lowest ID on a tie), if anyone scored."""
        top = self.standings(1)
        return top[0][0] if top else None


@dataclass
class QuizSession:
    """The host, kind and first stop request of a running game (quiz, word chain or guess the song)."""

    host_id: int
    game: str = "quiz"
    # The thread the game plays in, when it opened one (set before anything is posted there).
    thread_id: int | None = None
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    stopped_by: int | None = None
    task: asyncio.Task[Any] | None = field(default=None, repr=False)

    def request_stop(self, user_id: int) -> None:
        """Record the first authorized request and wake any waiting game loop."""
        if not self.stopped.is_set():
            self.stopped_by = user_id
            self.stopped.set()


class _EndOfQuestions:
    """Distinguishes exhaustion from a question in the queue."""


class QuestionFeed:
    """Buffer questions for one quiz and retain the producer's terminal error.

    Attributes:
        target: Expected number of questions, adjusted as the consumer skips any.
        played: Number of questions successfully posted.
        error: Exception the producer encountered, if any.
    """

    END = _EndOfQuestions()

    def __init__(
        self, questions: AsyncGenerator[QuizQuestion, None] | list[QuizQuestion], target: int | None = None,
    ) -> None:
        """Start a producer for a question stream or a prewritten list."""
        if target is None:
            if not isinstance(questions, list):
                raise ValueError("A streaming question feed needs a target")
            target = len(questions)
        self.target = target
        self.played = 0
        self.error: Exception | None = None
        self._queue: asyncio.Queue[QuizQuestion | _EndOfQuestions] = asyncio.Queue(maxsize=LOOKAHEAD)
        self._closed = False
        self._ended = False
        self._producer = asyncio.create_task(self._produce(questions))

    async def _produce(self, questions: AsyncGenerator[QuizQuestion, None] | list[QuizQuestion]) -> None:
        """Fill the queue until the source ends, fails, or is cancelled."""
        try:
            if isinstance(questions, list):
                for question in questions:
                    await self._queue.put(question)
            else:
                async with aclosing(questions):
                    async for question in questions:
                        await self._queue.put(question)
        except Exception as error:
            # The consumer can still play buffered questions before handling the error.
            self.error = error
            _LOGGER.error("Quiz question feed ended with a producer error", exc_info=True)
        await self._queue.put(self.END)

    async def next(self, stopper: asyncio.Event | None = None) -> QuizQuestion | None:
        """Return the next question, or None once the feed ends or play stops."""
        if self._ended or (stopper is not None and stopper.is_set()):
            return None
        if stopper is None:
            item = await self._queue.get()
        else:
            get_question = asyncio.create_task(self._queue.get())
            wait_for_stop = asyncio.create_task(stopper.wait())
            try:
                await asyncio.wait((get_question, wait_for_stop), return_when=asyncio.FIRST_COMPLETED)
                if stopper.is_set():
                    return None
                item = get_question.result()
            finally:
                get_question.cancel()
                wait_for_stop.cancel()
                await asyncio.wait((get_question, wait_for_stop))
        if isinstance(item, _EndOfQuestions) or self._closed:
            self._ended = True
            return None
        return item

    async def close(self) -> None:
        """Cancel pending generation and wake any consumer waiting for a question."""
        if not self._closed:
            self._closed = self._ended = True
            self._producer.cancel()
            while not self._queue.empty():
                self._queue.get_nowait()
            self._queue.put_nowait(self.END)
        await asyncio.wait((self._producer,))
        if not self._producer.cancelled():
            self._producer.result()
