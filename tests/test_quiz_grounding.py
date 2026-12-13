"""Quiz options come from real memory/members, are deduplicated, and rounds settle when everyone answered."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Sequence

import discord
import pytest

from cogs.games import GamesCog
from cogs.games_lib.quiz import QuizLimits, QuizQuestion, QuizRound, QuizSession, parse_question, similarity
import test_games
from test_games import GUILD_ID, MEMORY, META, FakeChannel, FakeGuild, _memory, _reply

# Reuse the games suite fixtures (pytest finds fixtures by their module attribute).
store = test_games.store
cog = test_games.cog

PEOPLE_MEMORY = "小明說這週的聚餐由小華負責訂位，小美負責帶桌遊。"
NAMES = {"小明": "小明", "小華": "小華", "小美": "小美", "小強": "小強", "小芳": "小芳"}


def _people_reply(options: list[str], answer: int = 0, question: str = "誰負責訂位？") -> str:
    return json.dumps({"question": question, "options": options, "answer": answer}, ensure_ascii=False)


def test_an_option_that_is_neither_in_the_memory_nor_a_member_is_rejected() -> None:
    made_up = _reply(options=["豬豬拉麵", "牛牛火鍋", "雞雞咖哩", "虛構小館"])

    assert parse_question(made_up, MEMORY, META) is None
    assert parse_question(_reply(), MEMORY, META) is not None


def test_a_wrong_option_may_be_the_name_of_a_real_member() -> None:
    reply = _people_reply(["小華", "小明", "小強", "小芳"])

    question = parse_question(reply, PEOPLE_MEMORY, META, names=NAMES)

    assert question is not None and question.options == ["小華", "小明", "小強", "小芳"]


def test_an_invented_person_is_replaced_by_a_real_member_when_the_answer_is_a_name() -> None:
    reply = _people_reply(["小華", "路人甲", "不存在的人", "小明"])

    question = parse_question(reply, PEOPLE_MEMORY, META, names=NAMES)

    assert question is not None
    assert question.options[0] == "小華" and question.answer == 0
    assert set(question.options) <= set(NAMES), "every option is a real member now"
    assert len(set(question.options)) == 4


def test_an_invented_person_drops_the_question_when_the_answer_is_not_a_name() -> None:
    reply = _reply(options=["豬豬拉麵", "牛牛火鍋", "路人甲", "羊羊壽司"])

    assert parse_question(reply, MEMORY, META, names=NAMES) is None


def test_a_hidden_members_name_in_the_question_or_options_drops_the_question() -> None:
    hidden = ["阿隱"]
    in_question = _people_reply(["小華", "小明", "小強", "小芳"], question="阿隱覺得誰負責訂位？")
    in_option = _people_reply(["小華", "小明", "阿隱", "小芳"])

    assert parse_question(in_question, PEOPLE_MEMORY, META, names=NAMES, banned=hidden) is None
    names_with_hidden = {**NAMES, "阿隱": "阿隱"}
    assert parse_question(in_option, PEOPLE_MEMORY, META, names=names_with_hidden, banned=hidden) is None
    assert parse_question(_people_reply(["小華", "小明", "小強", "小芳"]), PEOPLE_MEMORY, META, names=NAMES, banned=hidden)


def test_a_chinese_quiz_needs_a_question_in_chinese() -> None:
    english = _reply(question="Which shop did Ming recommend?")

    assert parse_question(english, MEMORY, META, cjk_language=True) is None
    assert parse_question(english, MEMORY, META, cjk_language=False) is not None
    assert parse_question(_reply(), MEMORY, META, cjk_language=True) is not None


def test_a_reworded_question_is_far_more_similar_than_an_unrelated_one() -> None:
    limits = QuizLimits()

    assert similarity("小明推薦了哪家拉麵店？", "小明推薦了哪家拉麵店呢？") >= limits.similarity_threshold
    assert similarity("小明推薦了哪家拉麵店？", "週五聚餐誰負責訂位？") < limits.similarity_threshold
    assert similarity("", "任何問題") == 0.0


def test_quiz_limits_read_the_config_and_clamp_bad_values() -> None:
    limits = QuizLimits.from_config({"similarity_threshold": 5, "candidate_ratio": 0, "max_call_ratio": "x"})

    assert (limits.similarity_threshold, limits.candidate_ratio, limits.max_call_ratio) == (1.0, 1, QuizLimits().max_call_ratio)
    assert QuizLimits.from_config(None) == QuizLimits()


@pytest.mark.asyncio
async def test_a_reworded_question_is_dropped_by_the_stream(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    cog.bot.vector_manager.store.memories = [_memory(MEMORY + "（甲）"), _memory(MEMORY + "（乙）"), _memory(MEMORY + "（丙）")]
    questions = {
        "（甲）": ("小明推薦了哪家拉麵店？", "豬豬拉麵"),
        "（乙）": ("小明推薦了哪家拉麵店呢？", "牛牛火鍋"),
        "（丙）": ("週五晚上大家約好一起去吃什麼？", "雞雞咖哩"),
    }

    async def write(orchestrator: Any, guild_id: str, memory: str, charge: Any, avoid: Sequence[str] = (), **_: Any) -> str:
        text, answer = questions[memory[-3:]]
        return _reply(question=text, options=[answer, *[o for o in ("豬豬拉麵", "牛牛火鍋", "雞雞咖哩", "羊羊壽司") if o != answer][:3]])

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)

    got = await cog.make_questions(FakeGuild(), 3)

    assert [q.question for q in got] == ["小明推薦了哪家拉麵店？", "週五晚上大家約好一起去吃什麼？"]


# ------------------------------------------------------------------ settling and votes


def test_a_round_ends_as_soon_as_every_expected_player_answered() -> None:
    quiz_round = QuizRound(QuizQuestion("q", ["a", "b", "c", "d"], 0), started_at=0.0, expected_players=frozenset({1, 2}))

    quiz_round.answer(1, 0, 1.0)
    assert not quiz_round.advance.is_set()
    quiz_round.answer(3, 1, 1.5)  # a late joiner does not settle the round
    assert not quiz_round.advance.is_set()
    quiz_round.answer(2, 2, 2.0)
    assert quiz_round.advance.is_set()


def test_the_first_round_awaits_the_humans_in_the_thread() -> None:
    guild = SimpleNamespace(get_member=lambda uid: SimpleNamespace(id=uid, bot=uid == 12))
    thread = SimpleNamespace(type=discord.ChannelType.public_thread, members=[SimpleNamespace(id=i) for i in (10, 11, 12)])
    session = QuizSession(10)
    cog = GamesCog.__new__(GamesCog)

    assert cog._initial_players(guild, thread, session) == frozenset({10, 11})
    alone = SimpleNamespace(type=discord.ChannelType.public_thread, members=[SimpleNamespace(id=10), SimpleNamespace(id=12)])
    assert cog._initial_players(guild, alone, session) == frozenset(), "a host alone never settles the round"
    assert cog._initial_players(guild, SimpleNamespace(type=discord.ChannelType.text, members=[]), session) == frozenset()


@pytest.mark.asyncio
async def test_the_first_question_is_settled_once_everyone_in_the_thread_answered(cog: GamesCog) -> None:
    cog.answer_seconds = 60
    cog.pause_seconds = 0
    thread = FakeChannel({10: lambda q: q.answer, 11: lambda q: (q.answer + 1) % 4})
    thread.type = discord.ChannelType.public_thread
    thread.members = [SimpleNamespace(id=10), SimpleNamespace(id=11)]
    guild = SimpleNamespace(id=GUILD_ID, get_member=lambda uid: SimpleNamespace(id=uid, bot=False))
    question = parse_question(_reply(), MEMORY, META)

    board = await asyncio.wait_for(cog.run_quiz(thread, guild, [question], session=QuizSession(10)), timeout=5)

    assert set(board.totals) == {10}, "settled at once, long before the 60 second window"


def test_the_answer_shows_who_picked_what_and_only_counts_hidden_members(cog: GamesCog) -> None:
    guild = SimpleNamespace(id=GUILD_ID)
    quiz_round = QuizRound(QuizQuestion("q", ["a", "b", "c", "d"], 0), started_at=0.0)
    for user, option in ((10, 0), (13, 0), (11, 1)):  # member 13 opted out in the fixture
        quiz_round.answer(user, option, 1.0)

    text = cog.votes_text(guild, quiz_round)

    first, second = text.splitlines()
    assert "<@10>" in first and "<@13>" not in first and "votes_anonymous|count=1" in first
    assert "<@11>" in second
    assert "<@13>" not in text
    assert cog.votes_text(guild, quiz_round, interrupted=True) == ""


def test_nobody_is_named_when_the_opt_out_list_cannot_be_read(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(guild_id: int) -> set[int]:
        raise OSError("unreadable")

    monkeypatch.setattr(cog.store, "read_optouts", broken)
    quiz_round = QuizRound(QuizQuestion("q", ["a", "b", "c", "d"], 0), started_at=0.0)
    quiz_round.answer(10, 0, 1.0)

    assert "<@10>" not in cog.votes_text(SimpleNamespace(id=GUILD_ID), quiz_round)
    assert cog._quiz_member_names(SimpleNamespace(id=GUILD_ID, members=[SimpleNamespace(id=1, display_name="小明", bot=False)])) == ({}, [])


def test_member_names_offer_visible_members_and_ban_hidden_ones(cog: GamesCog) -> None:
    members = [
        SimpleNamespace(id=1, display_name="小明", global_name=None, name="ming", bot=False),
        SimpleNamespace(id=13, display_name="阿隱", global_name="Hidden", name="hid", bot=False),
        SimpleNamespace(id=2, display_name="機器人", global_name=None, name="bot", bot=True),
    ]

    names, banned = cog._quiz_member_names(SimpleNamespace(id=GUILD_ID, members=members))

    assert names == {"小明": "小明"}
    assert set(banned) == {"阿隱", "hidden", "hid", "<@13>", "<@!13>"}  # mention syntax is banned too


def test_a_member_named_like_a_month_does_not_corrupt_a_non_person_question() -> None:
    names = {"may": "May", "carol": "Carol", "alice": "Alice", "bob": "Bob"}
    memory = "The meetup is in May, after the April social."
    reply = json.dumps({"question": "Which month is the meetup?", "options": ["May", "June", "July", "August"], "answer": 0})

    assert parse_question(reply, memory, META, names=names) is None, "dropped, never turned into May/Carol/Alice/Bob"
    who = json.dumps({"question": "Who runs the meetup?", "options": ["May", "Zed", "Yan", "Xia"], "answer": 0})
    repaired = parse_question(who, memory, META, names=names)
    assert repaired is not None and set(repaired.options) <= {"May", "Carol", "Alice", "Bob"}


def test_hidden_members_mentions_are_banned_as_well_as_their_names(cog: GamesCog) -> None:
    hidden = SimpleNamespace(id=13, display_name="阿隱", global_name=None, name="hid", bot=False)

    _, banned = cog._quiz_member_names(SimpleNamespace(id=GUILD_ID, members=[hidden]))

    assert "<@13>" in banned and "<@!13>" in banned
    note = "<@13> 也負責聚餐"
    reply = _people_reply(["小華", "小明", "<@13>", "小芳"])
    assert parse_question(reply, PEOPLE_MEMORY, META, names=NAMES, banned=banned, extra_text=note) is None


def test_a_rejected_reply_logs_why(caplog) -> None:
    from cogs.games_lib.quiz import parse_question

    with caplog.at_level("WARNING"):
        assert parse_question("not json", "some memory text here", {}) is None
        assert parse_question('{"question":"q","options":["a","b","c","d"],"answer":0}', "memory without it", {}) is None
    text = caplog.text
    assert "no JSON object in reply" in text and "correct option not found in memory" in text
