"""A 30-question quiz stays inside the per-member chat quota by waiting, and its attempts are capped."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

import test_games
from addons.rate_limiter import LimitRule, RateLimiter
from cogs.games import GamesCog
from cogs.games_lib import discord_quiz
from cogs.games_lib.quiz import MAX_QUIZ_ROUNDS, QuizLimits
from test_games import GUILD_ID, FakeGuild, _memory

# Reuse the games suite fixtures (pytest finds fixtures by their module attribute).
store = test_games.store
cog = test_games.cog

HOST_ID = 10
PER_MINUTE = 10


def _memories(count: int) -> list[SimpleNamespace]:
    """Memories with an answer each, the same three wrong options, and nothing else in common."""
    return [_memory(f"今天有人推薦了第{i}家店「店{i:02d}」，也聊到牛牛火鍋、雞雞咖哩和羊羊壽司。") for i in range(count)]


def _question_text(index: int) -> str:
    """A question sharing no character pairs with any other, so similarity never drops it."""
    return "".join(chr(0x4E00 + index * 11 + offset) for offset in range(8)) + "？"


class Clock:
    """A fake monotonic clock the quota waits advance instead of sleeping."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_thirty_questions_wait_for_the_minute_quota_instead_of_failing(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    waits: list[float] = []
    charged_at: list[float] = []
    cog.bot.rate_limiter = RateLimiter({"chat": LimitRule(PER_MINUTE, 60)}, clock=clock)
    cog.bot.vector_manager.store.memories = _memories(MAX_QUIZ_ROUNDS * 3)

    async def wait(signal: Any, stopper: Any, seconds: float) -> None:
        waits.append(seconds)
        clock.now += seconds

    async def write(orchestrator: Any, guild_id: str, memory: str, charge: Any, avoid: Sequence[str] = (), **_: Any) -> str:
        retry_after = charge()
        if retry_after:
            raise test_games.QuotaExhausted(retry_after)
        charged_at.append(clock.now)
        index = int(memory.split("第")[1].split("家")[0])
        options = [f"店{index:02d}", "牛牛火鍋", "雞雞咖哩", "羊羊壽司"]
        return json.dumps({"question": _question_text(index), "options": options, "answer": 0}, ensure_ascii=False)

    monkeypatch.setattr(discord_quiz, "_wait_for_either", wait)
    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)

    questions = await cog.make_questions(FakeGuild(), MAX_QUIZ_ROUNDS, host_id=HOST_ID)

    assert len(questions) == MAX_QUIZ_ROUNDS
    assert len(charged_at) == MAX_QUIZ_ROUNDS, "one model attempt per question when every reply is good"
    assert waits and max(waits) <= 60, "it waited for the window to open, never beyond the quiz wait limit"
    for start in charged_at:
        in_window = [moment for moment in charged_at if start <= moment < start + 60]
        assert len(in_window) <= PER_MINUTE, "never more than the per-minute quota inside any minute"


@pytest.mark.asyncio
async def test_attempts_are_capped_even_when_every_reply_is_bad_and_models_fall_back(
    cog: GamesCog, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    models_per_call = 3
    cog.bot.rate_limiter = RateLimiter({"chat": LimitRule(0, 60)})  # unlimited: only the attempt budget applies
    cog.bot.vector_manager.store.memories = _memories(MAX_QUIZ_ROUNDS * 3)

    async def write(orchestrator: Any, guild_id: str, memory: str, charge: Any, avoid: Sequence[str] = (), **_: Any) -> str:
        nonlocal attempts
        for _model in range(models_per_call):  # every fallback model is charged, like game_writer._ask
            assert charge() == 0
            attempts += 1
        return "not json"

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)

    questions = await cog.make_questions(FakeGuild(), MAX_QUIZ_ROUNDS, host_id=HOST_ID)

    budget = int(MAX_QUIZ_ROUNDS * QuizLimits().max_call_ratio)
    assert questions == []
    assert budget <= attempts <= budget + discord_quiz.MAX_MODEL_CALLS * (models_per_call - 1), "the budget bounds the host's spend"
