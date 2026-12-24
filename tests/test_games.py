"""The server quiz: grounded questions from episodic memories, scoring, and game points."""

from __future__ import annotations

import json
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator, List, Optional, Sequence

import discord
import pytest

from cogs.community_lib.store import CommunityStore
from cogs.games import GamesCog, GuessRound
from cogs.games_lib.quiz import BASE_POINTS, STREAK_CAP, STREAK_POINTS, QuizQuestion, QuizRound, QuizScoreboard, parse_question, points_for, usable_memory

ROOT = Path(__file__).resolve().parents[1]
GUILD_ID = 42
MEMORY = "小明在 #美食 推薦了一家叫做「豬豬拉麵」的店，也聊到牛牛火鍋、雞雞咖哩和羊羊壽司，大家約好週五晚上一起去吃。"
META = {"channel_id": "500", "start_timestamp": 1761400000.5, "jump_url": "https://discord.com/channels/42/500/1", "author_ids": ["7"]}


def _reply(**overrides: Any) -> str:
    data = {"question": "小明推薦了哪家店？", "options": ["豬豬拉麵", "牛牛火鍋", "雞雞咖哩", "羊羊壽司"], "answer": 0}
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


# ------------------------------------------------------------------ questions


def test_a_grounded_question_keeps_its_source() -> None:
    question = parse_question("```json\n" + _reply() + "\n```", MEMORY, META)

    assert question == QuizQuestion(
        question="小明推薦了哪家店？",
        options=["豬豬拉麵", "牛牛火鍋", "雞雞咖哩", "羊羊壽司"],
        answer=0,
        channel_id="500",
        timestamp=1761400000.5,
        jump_url="https://discord.com/channels/42/500/1",
    )


@pytest.mark.parametrize(
    "reply",
    [
        _reply(options=["豬豬拉麵", "牛牛火鍋", "雞雞咖哩", "虛構小館"], answer=3),  # the marked answer is not in the memory: made up
        _reply(options=["豬豬拉麵", "牛牛火鍋", "雞雞咖哩"]),
        _reply(options=["豬豬拉麵", "豬豬 拉麵", "雞雞咖哩", "羊羊壽司"]),  # duplicates
        _reply(options=["豬豬拉麵", "", "雞雞咖哩", "羊羊壽司"]),
        _reply(answer=4),
        _reply(answer=True),
        _reply(question=""),
        "not json at all",
        "{broken json",
    ],
)
def test_bad_or_made_up_questions_are_dropped(reply: str) -> None:
    assert parse_question(reply, MEMORY, META) is None


def test_memories_need_text_and_must_exclude_hidden_authors() -> None:
    """Reject a conversation summary that could quote an opted-out participant."""
    assert usable_memory(META, MEMORY, hidden=[]) is True
    assert usable_memory(META, MEMORY, hidden=[7]) is False
    assert usable_memory({"author_ids": ["7", "8"]}, MEMORY, hidden=[7]) is False
    assert usable_memory({"user_ids": ["7", "8"]}, MEMORY, hidden=[7]) is False
    assert usable_memory(META, "短", hidden=[]) is False


# ------------------------------------------------------------------ scoring


def test_faster_correct_answers_score_more_and_only_the_first_answer_counts() -> None:
    quiz_round = QuizRound(question=QuizQuestion("q", ["a", "b", "c", "d"], 2), started_at=100.0)

    assert quiz_round.answer(1, 2, 100.0) is True
    assert quiz_round.answer(2, 2, 110.0) is True
    assert quiz_round.answer(3, 0, 101.0) is True
    assert quiz_round.answer(1, 0, 102.0) is False

    assert quiz_round.points() == {1: 1000, 2: 750}
    assert points_for(30) == BASE_POINTS
    board = QuizScoreboard()
    board.add({1: 10, 2: 30})
    board.add({1: 25})
    assert board.standings() == [(1, 35), (2, 30)]


def test_game_points_are_summed_per_player_and_period(tmp_path: Path) -> None:
    store = CommunityStore(tmp_path / "community.db")
    store.add_game_scores(GUILD_ID, "quiz", {1: 500, 2: 0}, 100.0)
    store.add_game_scores(GUILD_ID, "quiz", {1: 200, 3: 900}, 200.0)
    store.add_game_scores(99, "quiz", {1: 5000}, 200.0)

    assert store.game_points(GUILD_ID) == [(3, 900), (1, 700)]
    assert store.game_points(GUILD_ID, since=150) == [(3, 900), (1, 200)]


# ------------------------------------------------------------------ cog


class FakeLang:
    def translate(self, guild_id: str, *keys: str, **kwargs: Any) -> str:
        return f"{keys[-1]}|" + "|".join(f"{k}={v}" for k, v in sorted(kwargs.items()))


class FakeMessage:
    def __init__(self, embed: Any, view: Any) -> None:
        self.embed, self.view = embed, view
        self.edits: list = []

    async def edit(self, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> None:
        self.edits.append((embed, view))


class FakeChannel:
    """Every player answers as soon as a question is posted."""

    def __init__(self, picks: dict) -> None:
        self.id = 500
        self.picks = picks
        self.sent: List[FakeMessage] = []
        self.sent_text: List[str] = []

    async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
        if content is not None:
            self.sent_text.append(content)
            return FakeMessage(None, None)
        message = FakeMessage(embed, view)
        if hasattr(view, "round"):
            for user_id, pick in self.picks.items():
                view.round.answer(user_id, pick(view.round.question), view.round.started_at + 2)
        self.sent.append(message)
        return message


class FakeVectorStore:
    def __init__(self, memories: list) -> None:
        self.memories = memories
        self.calls: list = []

    async def sample_memories(self, guild_id: str, limit: int, channel_id: Optional[str] = None, since: Optional[float] = None) -> list:
        self.calls.append((guild_id, limit, channel_id, since))
        return self.memories[:limit]


def _memory(text: str, authors: Optional[list] = None, channel_id: str = "500") -> SimpleNamespace:
    return SimpleNamespace(content=text, metadata={**META, "author_ids": authors or ["7"], "channel_id": channel_id})


class FakeTextChannel:
    def __init__(self, public: bool) -> None:
        self.public = public
        self.guild = SimpleNamespace(default_role=object())
        self.overwrites: dict = {}

    def permissions_for(self, role: Any) -> Any:
        return SimpleNamespace(view_channel=self.public, read_message_history=self.public)


class FakeGuild:
    """Channel 500 is public, 501 is restricted, 502 is where a private quiz runs."""

    id = GUILD_ID
    default_role = object()
    channels = {500: FakeTextChannel(True), 501: FakeTextChannel(False), 502: FakeTextChannel(False)}

    def get_channel_or_thread(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)


@pytest.fixture
def store(tmp_path: Path) -> CommunityStore:
    return CommunityStore(tmp_path / "community.db")


@pytest.fixture
def cog(store: CommunityStore) -> GamesCog:
    memories = [
        _memory(MEMORY),
        _memory(MEMORY, ["13"]),
        _memory("太短"),
        _memory(MEMORY + "（第二次）"),
        _memory(MEMORY + "（私密頻道）", channel_id="501"),
        _memory(MEMORY + "（這裡）", channel_id="502"),
        _memory(MEMORY + "（已刪除的頻道）", channel_id="999"),
    ]
    bot = SimpleNamespace(orchestrator=object(), vector_manager=SimpleNamespace(store=FakeVectorStore(memories)))
    instance = GamesCog(bot, store=store)
    instance.lang_manager = FakeLang()
    instance.answer_seconds = 0
    instance.pause_seconds = 0
    store.set_optout(GUILD_ID, 13, True)
    return instance


@pytest.mark.asyncio
async def test_questions_come_from_usable_memories_only(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []

    async def fake_write(
        orchestrator: Any, guild_id: str, memory_text: str, charge: Any = None, avoid: Sequence[str] = (), **_: Any,
    ) -> str:
        seen.append(memory_text)
        answer = memory_text.partition("（")[2].rstrip("）") or "豬豬拉麵"
        return _reply(question=f"{answer}是什麼？", options=[answer, "牛牛火鍋", "雞雞咖哩", "羊羊壽司"])

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", fake_write)

    questions = await cog.make_questions(FakeGuild(), 7, channel_id="500", since=10.0, here=502)

    # Skipped: the hidden author's memory, the short one, and those from a restricted or unknown channel.
    assert len(questions) == 3
    assert sorted(seen) == sorted([MEMORY, MEMORY + "（第二次）", MEMORY + "（這裡）"])
    assert cog.bot.vector_manager.store.calls == [(str(GUILD_ID), 21, "500", 10.0)]


@pytest.mark.asyncio
async def test_a_quiz_shows_answers_with_sources_and_records_points(cog: GamesCog, store: CommunityStore) -> None:
    question = parse_question(_reply(), MEMORY, META)
    channel = FakeChannel({10: lambda q: q.answer, 11: lambda q: (q.answer + 1) % 4})
    guild = SimpleNamespace(id=GUILD_ID)

    board = await cog.run_quiz(channel, guild, [question, question])

    assert board.totals == {10: 2 * points_for(2) + STREAK_POINTS}
    first, second, final = channel.sent
    answer_embed = first.edits[0][0]
    fields = {field.name: field.value for field in answer_embed.fields}
    assert fields["result|"] == "correct_rate|answered=2|count=1|rate=50"
    assert fields["source|"] == "<#500> · <t:1761400000:D> · [source_link|](https://discord.com/channels/42/500/1)"
    assert fields["standings|"] == f"🥇 <@10> · {points_for(2):,}"
    assert "✅ **A.** 豬豬拉麵" in answer_embed.description
    assert first.edits[0][1] is None  # buttons removed
    assert final.embed.title == "final_title|"
    assert store.game_points(GUILD_ID) == [(10, 2 * points_for(2) + STREAK_POINTS)]
    assert final.embed.description.endswith("mvp_line|correct=2|points=2,000|streak=2|user=<@10>")


@pytest.mark.parametrize("folder", ["en_US", "zh_TW", "zh_CN", "ja_JP"])
def test_every_language_has_the_same_game_texts(folder: str) -> None:
    def keys(lang: str) -> set:
        return set(json.loads((ROOT / "translations" / lang / "commands" / "games.json").read_text("utf-8"))["responses"])

    assert keys(folder) == keys("en_US")


# ------------------------------------------------------------------ word chain

from cogs.games_lib.chain import BOT_PLAYER, WORD_POINTS, WordChain, chains, last_char, normalise_word  # noqa: E402


def test_only_single_words_count_as_moves() -> None:
    assert normalise_word(" 蘋果 ") == "蘋果"
    assert normalise_word("Apple") == "apple"
    assert normalise_word("ｒｉｖｅｒ") == "river"  # full-width letters
    assert normalise_word("哈哈 好笑") is None
    assert normalise_word("果") is None
    assert normalise_word("這是一句很長很長的話吧") is None
    assert normalise_word("ok!") is None


def test_words_chain_by_their_last_character() -> None:
    assert chains("蘋果", "果汁") and chains("apple", "egg")
    assert not chains("蘋果", "汁液")
    assert last_char("コーヒー") == "ヒ" and chains("コーヒー", "ひこうき") and chains("コーヒー", "ヒント")
    assert chains("でんしゃ", "やま")  # small kana count as large
    assert chains("蘋果", "過年", homophones=True) and not chains("蘋果", "過年")


def test_the_chain_refuses_repeats_dead_ends_and_double_turns() -> None:
    chain = WordChain("蘋果")

    assert chain.play("汁液", 1) == "wrong_start"
    assert chain.play("果汁", 1) is None
    assert chain.play("汁水", 1) == "twice"
    assert chain.play("汁水", 2) is None
    assert chain.play("水果", 1) is None
    assert chain.play("果汁", 2) == "used"
    assert WordChain("みかん").problem("みかん", 1) == "wrong_start"
    assert WordChain("りんご").problem("ごはん", 1) == "dead_end"
    assert chain.play("果醬", BOT_PLAYER) is None

    assert chain.counts() == {1: 2, 2: 1}
    assert chain.points() == {1: 2 * WORD_POINTS, 2: WORD_POINTS}


class ChainMessage:
    def __init__(self, channel: Any, author_id: int, content: str, bot: bool = False) -> None:
        self.channel = channel
        self.author = SimpleNamespace(id=author_id, bot=bot)
        self.content = content
        self.reactions: list = []

    async def add_reaction(self, emoji: str) -> None:
        self.reactions.append(emoji)


class ChainChannel:
    def __init__(self) -> None:
        self.id = 600
        self.sent: list = []

    async def send(self, content: Any = None, embed: Any = None, allowed_mentions: Any = None) -> None:
        self.sent.append(content if embed is None else embed)


@pytest.mark.asyncio
async def test_a_word_chain_takes_moves_lets_the_bot_step_in_and_records_points(
    cog: GamesCog, store: CommunityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    asked: list = []

    async def fake_word(
        orchestrator: Any, guild_id: str, language: str, start: str, used: Any, max_length: int, charge: Any = None
    ) -> str:
        asked.append(start)
        return "「汁液」"

    monkeypatch.setitem(GamesCog.bot_word.__globals__, "write_chain_word", fake_word)
    cog.chain_idle_seconds = 0.2
    channel, guild = ChainChannel(), SimpleNamespace(id=GUILD_ID)
    game = asyncio.create_task(cog.run_chain(channel, guild, WordChain("蘋果")))
    await asyncio.sleep(0)

    chat = ChainMessage(channel, 10, "大家好 今天吃什麼")
    first = ChainMessage(channel, 10, "果汁")
    again = ChainMessage(channel, 10, "汁液")
    wrong = ChainMessage(channel, 11, "蛋糕")
    assert await cog.handle_message(chat) is False
    assert await cog.handle_message(first) is True
    assert await cog.handle_message(again) is True
    assert await cog.handle_message(wrong) is True
    assert (first.reactions, again.reactions, wrong.reactions) == (["✅"], ["⏳"], ["❌"])

    chain = await game

    assert chain.words == ["蘋果", "果汁", "汁液"]
    assert chain.players == [BOT_PLAYER, 10, BOT_PLAYER]
    assert asked == ["the character 汁"]
    assert channel.sent[:2] == ["chain_first|word=蘋果", "chain_bot_move|word=汁液"]
    result = channel.sent[-1]
    assert result.description == "chain_over|count=2|last=汁液"
    assert {f.name: f.value for f in result.fields}["standings|"] == "chain_player|count=1|user=<@10>"
    assert store.game_points(GUILD_ID) == [(10, WORD_POINTS)]
    assert await cog.handle_message(ChainMessage(channel, 10, "液體")) is False  # the game is over


# ------------------------------------------------------------------ guess the song

from cogs.games_lib import song_guess  # noqa: E402

TITLE_JP = "YOASOBI「夜に駆ける」 Official Music Video"
TITLE_ZH = "周杰倫 Jay Chou【告白氣球 Love Confession】Official MV"
TITLE_EN = "Ed Sheeran - Shape of You (Official Music Video) [4K]"


@pytest.mark.parametrize(
    "guess, title",
    [
        ("夜に駆ける", TITLE_JP),
        ("yoasobi", TITLE_JP),
        ("告白气球", TITLE_ZH),  # Simplified for a Traditional title
        ("love confession", TITLE_ZH),
        ("周杰倫", TITLE_ZH),
        ("shape of u", TITLE_EN),
        ("Shape Of You!!", TITLE_EN),
    ],
)
def test_close_guesses_of_the_song_or_artist_count(guess: str, title: str) -> None:
    assert song_guess.is_correct(guess, title)


@pytest.mark.parametrize("guess", ["you", "official music video", "4k", "a", "Perfect"])
def test_noise_and_wrong_guesses_do_not_count(guess: str) -> None:
    assert not song_guess.is_correct(guess, TITLE_EN)


def test_the_answer_is_shown_without_tags_and_the_clip_starts_mid_song() -> None:
    import random as random_module

    assert song_guess.answer_name(TITLE_EN) == "Ed Sheeran - Shape of You"
    assert song_guess.answer_name(TITLE_ZH) == "周杰倫 Jay Chou【告白氣球 Love Confession】"
    assert song_guess.clip_start(30) == 0.0
    starts = {song_guess.clip_start(200, random_module.Random(seed)) for seed in range(50)}
    assert min(starts) >= 40 and max(starts) <= 120
    assert song_guess.points_for(0) == 1000 and song_guess.points_for(30) == 500


def _song_guild() -> Any:
    """A guild where the text channel 1 and voice channel 2 of ``FakeMusic``'s play log are public."""
    return SimpleNamespace(id=GUILD_ID, get_channel={1: FakeTextChannel(True), 2: FakeTextChannel(True)}.get)


class FakeVoiceClient:
    def __init__(self) -> None:
        self.played: list = []
        self.playing = False
        self.source: Any = None
        self.disconnected = False

    def play(self, source: Any) -> None:
        if self.playing:
            raise discord.ClientException("Already playing audio.")
        self.played.append(source)
        self.playing, self.source = True, source

    def stop(self) -> None:
        self.playing, self.source, self.paused = False, None, False

    def pause(self) -> None:
        self.playing, self.paused = False, True

    def is_paused(self) -> bool:
        return getattr(self, "paused", False)

    def is_connected(self) -> bool:
        return not self.disconnected

    async def disconnect(self) -> None:
        self.disconnected = True

    def is_playing(self) -> bool:
        return self.playing


class FakeMusic:
    def __init__(self, songs: dict) -> None:
        self.songs = songs
        self.state_manager = SimpleNamespace(get_state=lambda guild_id: SimpleNamespace(volume=0.4))
        self.audio_manager = SimpleNamespace(create_audio_source=self._source, delete_file=self._delete)
        self.downloads: list = []
        self.youtube = SimpleNamespace(resolve_stream=self._resolve, download_audio=self._download)
        self.queue: list = []
        self.queue_manager = SimpleNamespace(is_queue_empty=lambda guild_id: not self.queue)
        self.sources: list = []
        self.played_next: list = []
        ids = dict.fromkeys(["a", "b", "c", *songs])
        self._taste_store = SimpleNamespace(
            plays_with_places=lambda *args: [(video_id, video_id, None, 0, 1, 2) for video_id in ids]
        )

    async def play_next(self, ctx: Any) -> None:
        self.played_next.append(ctx)

    def _source(self, song: dict, volume: float, start_offset: float) -> tuple:
        self.sources.append((song["video_id"], volume, start_offset))
        return ("source", song["video_id"])

    async def _delete(self, guild_id: int, path: str) -> None:
        self.deleted = getattr(self, "deleted", []) + [path]

    def _get_guild_folder(self, guild_id: int) -> tuple:
        return None, "downloads"

    async def _download(self, url: str, folder: str, ctx: Any) -> tuple:
        self.downloads.append(url.rsplit("=", 1)[1])
        return None, "download failed"

    async def _resolve(self, url: str, ctx: Any) -> tuple:
        video_id = url.rsplit("=", 1)[1]
        song = self.songs.get(video_id)
        return (dict(song, video_id=video_id), None) if song else (None, None)


class GuessChannel(ChainChannel):
    """Sends a guess from each player in ``guesses`` as soon as a round starts."""

    def __init__(self, cog: GamesCog, guesses: list) -> None:
        super().__init__()
        self.cog = cog
        self.guesses = guesses
        self.messages: list = []

    async def send(self, content: Any = None, embed: Any = None, allowed_mentions: Any = None) -> None:
        await super().send(content, embed, allowed_mentions)
        if embed is not None and embed.description.startswith("song_round|") and self.guesses:
            for author, text in self.guesses.pop(0):
                message = ChainMessage(self, author, text)
                message.raw_mentions = []
                self.messages.append(message)
                asyncio.get_running_loop().call_soon(asyncio.ensure_future, self.cog.handle_message(message))


import asyncio  # noqa: E402


@pytest.mark.asyncio
async def test_guess_the_song_plays_clips_and_the_first_right_guess_wins(cog: GamesCog, store: CommunityStore) -> None:
    music = FakeMusic(
        {
            "a": {"title": TITLE_EN, "duration": 200, "url": "https://youtu.be/a"},
            "c": {"title": TITLE_JP, "duration": 30, "url": "https://youtu.be/c"},
        }
    )
    cog.clip_seconds, cog.guess_seconds = 0.05, 0.1
    channel = GuessChannel(cog, [[(10, "perfect"), (11, "shape of you"), (10, "Shape of You")], [(12, "hello")]])
    voice = FakeVoiceClient()
    pool = [("a", TITLE_EN), ("b", "gone"), ("c", TITLE_JP)]

    board = await cog.run_song_game(channel, _song_guild(), voice, music, pool, 2, SimpleNamespace(id=1))

    assert [video for video, _, _ in music.sources] == ["a", "c"]  # "b" can't be played any more
    assert music.sources[1] == ("c", 0.4, 0.0) and 40 <= music.sources[0][2] <= 120
    assert list(board.totals) == [11]
    answers = [e for e in channel.sent if getattr(e, "title", None) == "song_round_title|number=1|total=2"]
    fields = {f.name: f.value for f in answers[-1].fields}
    assert answers[-1].description == "song_answer|title=Ed Sheeran - Shape of You|url=https://youtu.be/a"
    assert fields["result|"].startswith("song_winner|seconds=") and fields["result|"].endswith("user=<@11>")
    assert [m.reactions for m in channel.messages[:3]] == [[], ["✅"], []]
    last_round = [e for e in channel.sent if getattr(e, "title", None) == "song_round_title|number=2|total=2"][-1]
    assert {f.name: f.value for f in last_round.fields}["result|"] == "song_nobody|"
    assert voice.playing is False
    assert [user for user, _ in store.game_points(GUILD_ID)] == [11]


# ------------------------------------------------------------------ limits and timing (review follow-ups)


@pytest.mark.asyncio
async def test_question_writing_is_bounded_across_the_bot(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    from cogs.games import MAX_MODEL_CALLS

    in_flight, peak = 0, 0

    async def slow_write(
        orchestrator: Any, guild_id: str, memory_text: str, charge: Any = None, avoid: Sequence[str] = (), **_: Any,
    ) -> str:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return _reply()

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", slow_write)
    cog.bot.vector_manager.store.memories = [_memory(MEMORY + str(i)) for i in range(30)]

    await asyncio.gather(*(cog.make_questions(FakeGuild(), 10) for _ in range(3)))

    assert peak == MAX_MODEL_CALLS


def _interaction(user_id: int, channel_id: int) -> Any:
    return SimpleNamespace(user=SimpleNamespace(id=user_id), channel=SimpleNamespace(id=channel_id), guild_id=GUILD_ID)


def test_a_player_hosts_one_game_at_a_time(cog: GamesCog) -> None:
    cog._claim(_interaction(10, 500))

    assert cog._busy(_interaction(10, 501)) == "hosting|"
    assert cog._busy(_interaction(11, 500)) == "busy|"
    assert cog._busy(_interaction(11, 501)) is None
    cog._release(_interaction(10, 500))
    assert cog._busy(_interaction(10, 501)) is None


def test_games_stay_out_of_the_request_channel_and_admission_spends_no_quota(cog: GamesCog) -> None:
    hits: list = []
    cog.bot.rate_limiter = SimpleNamespace(hit=lambda bucket, user_id: hits.append(user_id) or 0)
    requests = SimpleNamespace(is_request_channel=lambda channel: channel.id == 777)
    cog.bot.get_cog = lambda name: SimpleNamespace(requests=requests) if name == "YTMusic" else None

    assert cog._busy(_interaction(14, 777)) == "request_channel|"
    assert cog._busy(_interaction(14, 500)) is None
    assert hits == []  # only model calls are charged


@pytest.mark.asyncio
async def test_a_reloaded_cog_shares_the_limits_and_unloading_stops_running_games(cog: GamesCog, store: CommunityStore) -> None:
    started = asyncio.Event()

    async def hosted_game() -> None:
        cog._claim(_interaction(10, 500))
        try:
            started.set()
            await asyncio.sleep(60)
        finally:
            cog._release(_interaction(10, 500))

    task = asyncio.create_task(hosted_game())
    await started.wait()
    reloaded = GamesCog(cog.bot, store=store)
    reloaded.lang_manager = FakeLang()

    assert reloaded._busy(_interaction(10, 501)) == "hosting|"
    assert reloaded.limits.model_slots is cog.limits.model_slots
    await cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reloaded._busy(_interaction(10, 501)) is None


@pytest.mark.asyncio
async def test_the_answer_clock_starts_once_the_question_is_posted(cog: GamesCog) -> None:
    clock = [100.0]
    cog._now = lambda: clock[0]
    rounds: list = []

    class SlowChannel(FakeChannel):
        async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
            clock[0] += 10  # Discord took 10 seconds to accept the message
            if view is not None:
                rounds.append(view.round)
            return FakeMessage(embed, view)

    question = parse_question(_reply(), MEMORY, META)
    await cog.run_quiz(SlowChannel({}), SimpleNamespace(id=GUILD_ID), [question])

    assert rounds[0].started_at == 110.0
    rounds[0].answer(10, question.answer, 110.0)
    assert rounds[0].points() == {10: BASE_POINTS * 2}


class FakeThread(FakeTextChannel):
    def __init__(self, public_parent: bool, private: bool) -> None:
        super().__init__(public_parent)  # a thread inherits its parent's permissions
        self.parent_id = 500
        self.parent = FakeTextChannel(public_parent)
        self.type = discord.ChannelType.private_thread if private else discord.ChannelType.public_thread


def test_a_private_thread_under_a_public_channel_is_not_public() -> None:
    guild = FakeGuild()
    guild.channels = {**FakeGuild.channels, 600: FakeThread(True, private=True), 601: FakeThread(True, private=False)}

    assert GamesCog._may_show(guild, "600", here=None) is False
    assert GamesCog._may_show(guild, "601", here=None) is True
    assert GamesCog._may_show(guild, "600", here=600) is True  # the quiz runs in that thread


def test_role_restrictions_override_the_default_roles_visibility() -> None:
    """Keep a channel with a read-history deny out of quizzes elsewhere."""
    guild = FakeGuild()
    channel = FakeTextChannel(True)
    channel.overwrites = {7: discord.PermissionOverwrite(read_message_history=False)}
    guild.channels = {500: channel}
    assert not GamesCog._may_show(guild, "500", here=502)


@pytest.mark.asyncio
async def test_a_question_whose_channel_became_private_is_not_posted(cog: GamesCog) -> None:
    guild = FakeGuild()
    guild.channels = dict(FakeGuild.channels)
    public = parse_question(_reply(), MEMORY, META)
    restricted_later = parse_question(_reply(), MEMORY, {**META, "channel_id": "501"})
    channel = FakeChannel({})
    channel.id = 502

    await cog.run_quiz(channel, guild, [restricted_later, public])

    first, final = channel.sent
    assert first.embed.title == "question_title|number=1|total=1"
    assert final.embed.title == "final_title|"


@pytest.mark.asyncio
async def test_a_clip_only_stops_its_own_audio_and_hands_queued_music_back(cog: GamesCog) -> None:
    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "u"}})
    voice = FakeVoiceClient()
    cog.clip_seconds, cog.guess_seconds = 0.05, 0.1
    channel, guild = ChainChannel(), SimpleNamespace(id=GUILD_ID)
    song = dict(music.songs["a"], video_id="a")

    async def someone_plays_music() -> None:
        await asyncio.sleep(0.02)
        voice.stop()
        voice.play("music")  # /play replaced the clip
        music.queue.append("next song")

    await asyncio.gather(cog.play_round(channel, guild, voice, music, song), someone_plays_music())
    assert voice.source == "music" and voice.playing

    # A second game in the same voice connection cannot start a clip over the music.
    with pytest.raises(discord.ClientException):
        await cog.play_round(channel, guild, voice, music, song)
    assert voice.source == "music"

    voice.stop()
    await cog._hand_back_voice(guild, channel, voice, music, joined=True, user=SimpleNamespace(id=1))
    assert len(music.played_next) == 1 and voice.disconnected is False
    music.queue.clear()
    await cog._hand_back_voice(guild, channel, voice, music, joined=True, user=SimpleNamespace(id=1))
    assert voice.disconnected is True


@pytest.mark.asyncio
async def test_queued_music_ends_the_song_game(cog: GamesCog) -> None:
    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "u"}})
    music.queue.append("song")
    channel = ChainChannel()

    await cog.run_song_game(channel, _song_guild(), FakeVoiceClient(), music, [("a", TITLE_EN)], 1, SimpleNamespace(id=1))

    assert channel.sent[0] == "song_interrupted|" and music.sources == []


# ------------------------------------------------------------------ third review follow-ups


# ------------------------------------------------------------------ quota with the real limiter and model loop

from addons.rate_limiter import LimitRule, RateLimiter  # noqa: E402
from llm import game_writer  # noqa: E402
from llm.game_writer import QuotaExhausted  # noqa: E402


class FakeModels:
    """The model fallback list: ``failing`` models raise, the next one answers ``reply``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, failing: int, reply: str) -> None:
        self.names = [f"bad{i}" for i in range(failing)] + ["good"]
        self.calls: list = []
        self.prompts: list[list[Any]] = []
        self.reply = reply
        globals_ = game_writer._ask.__globals__
        breaker = SimpleNamespace(is_available=lambda name: True, record_failure=lambda name, error: None,
                                  record_success=lambda name: None)
        monkeypatch.setitem(globals_, "get_model_circuit_breaker", lambda: breaker)
        monkeypatch.setitem(globals_, "create_model_instance", self._create)
        self.orchestrator = SimpleNamespace(model_manager=SimpleNamespace(get_model_priority_list=lambda kind: self.names))

    def _create(self, name: str, **kwargs: Any) -> Any:
        async def ainvoke(prompt: Any) -> Any:
            self.calls.append(name)
            self.prompts.append(prompt)
            if name != "good":
                raise RuntimeError("model down")
            return SimpleNamespace(content=self.reply)

        return SimpleNamespace(ainvoke=ainvoke)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 35])
async def test_question_writer_includes_recent_bounded_history(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    """Tell the model to avoid earlier facts and answers with a bounded list."""
    models = FakeModels(monkeypatch, failing=0, reply=_reply())
    questions = [f"Question {index}: " + "豬" * 140 + f" {index}?" for index in range(count)]

    await game_writer.write_question(models.orchestrator, "42", MEMORY, avoid=questions)

    rules, context = models.prompts[0]
    assert "same fact" in rules.content and "same answer" in rules.content
    memory, history = context.content.split("\n\nPreviously asked questions:\n", 1)
    assert memory == f"Memory:\n<<<{MEMORY}>>>"
    assert json.loads(history) == [question[:120] for question in questions[-30:]]


@pytest.mark.asyncio
async def test_question_writer_empty_history_preserves_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send the original memory-only prompt when no earlier questions exist."""
    models = FakeModels(monkeypatch, failing=0, reply=_reply())

    await game_writer.write_question(models.orchestrator, "42", MEMORY)
    await game_writer.write_question(models.orchestrator, "42", MEMORY, avoid=())

    prompt, empty_avoid_prompt = models.prompts
    assert [(part.type, part.content) for part in prompt] == [
        (part.type, part.content) for part in empty_avoid_prompt
    ]
    assert len(prompt) == 2
    assert "same fact" not in prompt[0].content and "same answer" not in prompt[0].content
    assert prompt[1].content == f"Memory:\n<<<{MEMORY}>>>"


def _limiter(allowed: int) -> RateLimiter:
    return RateLimiter({"chat": LimitRule(max_requests=allowed, per_seconds=3600)})


@pytest.mark.asyncio
async def test_each_fallback_model_attempt_is_charged(monkeypatch: pytest.MonkeyPatch) -> None:
    models = FakeModels(monkeypatch, failing=2, reply="果汁")
    limiter = _limiter(2)

    with pytest.raises(QuotaExhausted):
        await game_writer.write_chain_word(
            models.orchestrator, "42", "Chinese", "果", [], 8, charge=lambda: limiter.hit("chat", 10)
        )

    assert models.calls == ["bad0", "bad1"]  # the third attempt was refused


class QuizResponse:
    def __init__(self) -> None:
        self.sent: list = []
        self.ephemeral: list[bool] = []

    async def send_message(self, text: str, **kwargs: Any) -> None:
        self.sent.append(text)
        self.ephemeral.append(kwargs.get("ephemeral", False))

    async def defer(self) -> None:
        """Acknowledge a button press."""
        self.deferred = True


def _quiz_interaction(channel: Any) -> Any:
    return SimpleNamespace(
        guild=FakeGuild(),
        guild_id=GUILD_ID,
        channel=channel,
        channel_id=channel.id,
        user=SimpleNamespace(id=10, mention="<@10>"),
        response=QuizResponse(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining, expected", [(1, "question"), (0, "rate_limited")])
async def test_a_quiz_started_with_little_quota_left(
    cog: GamesCog, monkeypatch: pytest.MonkeyPatch, remaining: int, expected: str
) -> None:
    """Drain any generated questions and show the quota notice after a long refusal."""
    models = FakeModels(monkeypatch, failing=0, reply=_reply())
    cog.bot.orchestrator = models.orchestrator
    cog.bot.rate_limiter = _limiter(1)
    if remaining == 0:
        cog.bot.rate_limiter.hit("chat", 10)
    cog.answer_seconds = cog.pause_seconds = 0
    channel = FakeChannel({10: lambda question: question.answer})

    await GamesCog.quiz.callback(cog, _quiz_interaction(channel), rounds=3)

    if expected == "question":
        # One question is written with the one request left; the quiz plays it instead of giving up.
        assert len(models.calls) == 1
        assert channel.sent[0].embed.title == "question_title|number=1|total=3"
        assert channel.sent[-1].embed.title == "final_title|"
        assert f"<@10> · {points_for(2):,}" in channel.sent[-1].embed.description
        assert "rate_limited|seconds=3600" in channel.sent[-1].embed.description
        assert "final_short|count=1|total=3" in channel.sent[-1].embed.description
    else:
        assert models.calls == []
        assert "rate_limited|seconds=3600" in channel.sent_text


@pytest.mark.parametrize(("name", "value"), [("LOOKAHEAD", 3), ("QUOTA_WAIT_LIMIT_SECONDS", 60)])
def test_quiz_feed_and_quota_limits(name: str, value: int) -> None:
    """Pin the requested buffer size and inclusive quota-wait cutoff."""
    from cogs.games_lib import quiz

    assert getattr(quiz, name) == value


@pytest.mark.asyncio
async def test_quiz_retries_short_refusals_and_plays_the_question(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wait again on a second short refusal and charge before the successful write."""
    models = FakeModels(monkeypatch, failing=0, reply=_reply())
    cog.bot.orchestrator = models.orchestrator
    cog.bot.vector_manager.store.memories = [_memory(MEMORY)]
    decisions = iter((0.1, 0.1, 0.0))
    attempts: list[float] = []
    loop = asyncio.get_running_loop()

    def charge(bucket: str, host_id: int, guild_id: int) -> float:
        """Refuse two attempts for a short time and then grant the third."""
        assert (bucket, host_id, guild_id) == ("chat", 10, GUILD_ID)
        attempts.append(loop.time())
        return next(decisions)

    cog.bot.rate_limiter = SimpleNamespace(hit=charge)
    channel = FakeChannel({})
    await asyncio.wait_for(GamesCog.quiz.callback(cog, _quiz_interaction(channel), rounds=3), timeout=2)

    assert models.calls == ["good"]
    assert len(attempts) == 3
    assert all(later - earlier >= 0.09 for earlier, later in zip(attempts, attempts[1:]))
    assert channel.sent[0].embed.title == "question_title|number=1|total=3"
    assert "rate_limited|" not in channel.sent[-1].embed.description


@pytest.mark.asyncio
async def test_quiz_long_quota_refusal_ends_pending_short_waits(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    """Play a successful reply and report the long refusal without waiting a minute."""
    models = FakeModels(monkeypatch, failing=0, reply=_reply())
    cog.bot.orchestrator = models.orchestrator
    cog.bot.vector_manager.store.memories = [_memory(f"{MEMORY} {index}") for index in range(3)]
    decisions = iter((0.0, 60.0, 61.0))
    cog.bot.rate_limiter = SimpleNamespace(hit=lambda *_: next(decisions))
    channel = FakeChannel({})

    await asyncio.wait_for(GamesCog.quiz.callback(cog, _quiz_interaction(channel), rounds=3), timeout=1)

    assert models.calls == ["good"]
    assert channel.sent[0].embed.title == "question_title|number=1|total=3"
    assert channel.sent[-1].embed.title == "final_title|"
    assert "rate_limited|seconds=61" in channel.sent[-1].embed.description


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["stop", "close"])
async def test_quiz_quota_wait_releases_the_model_slot_and_can_end(
    cog: GamesCog, monkeypatch: pytest.MonkeyPatch, finish: str,
) -> None:
    """End a wait at the inclusive cutoff through Stop or feed cancellation."""
    from cogs.games_lib.quiz import QuestionFeed

    models = FakeModels(monkeypatch, failing=0, reply=_reply())
    cog.bot.orchestrator = models.orchestrator
    cog.limits.model_slots = asyncio.Semaphore(1)
    attempted, stopper = asyncio.Event(), asyncio.Event()

    def charge(bucket: str, host_id: int, guild_id: int) -> float:
        """Report a full minute of waiting before a model can be charged."""
        assert not attempted.is_set()
        attempted.set()
        return 60.0

    cog.bot.rate_limiter = SimpleNamespace(hit=charge)
    feed = QuestionFeed(cog.question_stream(FakeGuild(), 1, host_id=10, stopper=stopper), target=1)
    try:
        async with asyncio.TaskGroup() as tasks:
            # Do not give next() the stopper: the stream itself must end the wait.
            pending = tasks.create_task(feed.next())
            await asyncio.wait_for(attempted.wait(), timeout=1)
            assert not (await asyncio.wait((pending,), timeout=0.02))[0]
            await asyncio.wait_for(cog.limits.model_slots.acquire(), timeout=1)
            cog.limits.model_slots.release()
            if finish == "stop":
                stopper.set()
            else:
                await asyncio.wait_for(feed.close(), timeout=1)
            assert await asyncio.wait_for(pending, timeout=1) is None
        assert feed.error is None and models.calls == []
    finally:
        await feed.close()


@pytest.mark.asyncio
async def test_running_out_of_quota_ends_a_word_chain(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    models = FakeModels(monkeypatch, failing=0, reply="汁液")
    cog.bot.orchestrator = models.orchestrator
    cog.bot.rate_limiter = _limiter(1)
    cog.bot.rate_limiter.hit("chat", 10)
    cog.chain_idle_seconds = 0.1
    channel = ChainChannel()
    game = asyncio.create_task(cog.run_chain(channel, SimpleNamespace(id=GUILD_ID), WordChain("蘋果"), host_id=10))
    await asyncio.sleep(0)
    assert await cog.handle_message(ChainMessage(channel, 11, "果汁")) is True

    chain = await asyncio.wait_for(game, 2)

    assert models.calls == [] and chain.words == ["蘋果", "果汁"]
    assert channel.sent[1] == "chain_out_of_quota|"
    assert await cog.handle_message(ChainMessage(channel, 12, "汁液")) is False  # no longer listening


@pytest.mark.asyncio
async def test_the_music_idle_timer_is_paused_while_a_song_game_borrows_the_connection(cog: GamesCog) -> None:
    music = FakeMusic({})
    timer = asyncio.create_task(asyncio.sleep(60))
    music.disconnect_timers = {GUILD_ID: timer}
    started: list = []

    async def cancel(guild_id: int) -> None:
        music.disconnect_timers.pop(guild_id).cancel()

    async def start(guild_id: int, delay: float) -> None:
        started.append((guild_id, delay))

    music._cancel_disconnect_timer, music._start_disconnect_timer = cancel, start

    assert await GamesCog._pause_disconnect_timer(music, GUILD_ID) is True
    await asyncio.sleep(0)
    assert timer.cancelled()
    assert await GamesCog._pause_disconnect_timer(music, GUILD_ID) is False

    voice = FakeVoiceClient()
    await cog._hand_back_voice(SimpleNamespace(id=GUILD_ID), ChainChannel(), voice, music, False, None, restart_timer=True)
    assert started == [(GUILD_ID, 10)]

    voice.disconnected = True
    with pytest.raises(discord.ClientException):
        await cog.play_round(ChainChannel(), SimpleNamespace(id=GUILD_ID), voice, music, {"title": TITLE_EN, "video_id": "a"})


@pytest.mark.asyncio
async def test_a_clip_never_replaces_music_that_was_paused_meanwhile(cog: GamesCog) -> None:
    music = FakeMusic({})
    voice = FakeVoiceClient()
    voice.play("music")
    voice.pause()

    with pytest.raises(discord.ClientException):
        await cog.play_round(ChainChannel(), SimpleNamespace(id=GUILD_ID), voice, music, {"title": TITLE_EN, "video_id": "a"})
    assert voice.source == "music" and voice.is_paused()


@pytest.mark.asyncio
async def test_a_clip_paused_from_the_controls_is_stopped_when_the_round_ends(cog: GamesCog) -> None:
    music = FakeMusic({})
    voice = FakeVoiceClient()
    cog.clip_seconds, cog.guess_seconds = 0.05, 0.1

    async def pause_soon() -> None:
        await asyncio.sleep(0.01)
        voice.pause()

    await asyncio.gather(
        cog.play_round(ChainChannel(), SimpleNamespace(id=GUILD_ID), voice, music, {"title": TITLE_EN, "video_id": "a"}),
        pause_soon(),
    )
    assert voice.source is None and not voice.is_paused()


@pytest.mark.asyncio
async def test_the_server_stays_reserved_until_the_music_is_handed_back(cog: GamesCog) -> None:
    music = FakeMusic({})
    music.queue.append("song")
    reserved_during_handoff: list = []

    async def play_next(ctx: Any) -> None:
        reserved_during_handoff.append(GUILD_ID in cog.limits.song_guilds)

    music.play_next = play_next
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD_ID), guild_id=GUILD_ID, channel=SimpleNamespace(id=500), user=SimpleNamespace(id=10)
    )
    cog._claim(interaction)
    cog.limits.song_guilds.add(GUILD_ID)

    await cog._finish_song_game(interaction, FakeVoiceClient(), music, joined=True)

    assert reserved_during_handoff == [True]
    assert GUILD_ID not in cog.limits.song_guilds and cog._busy(_interaction(10, 500)) is None


@pytest.mark.asyncio
async def test_cancelling_a_quiz_stops_its_answer_buttons(cog: GamesCog) -> None:
    cog.answer_seconds = 60
    views: list = []

    class Channel(FakeChannel):
        async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
            if view is not None:
                views.append(view)
            return FakeMessage(embed, view)

    task = asyncio.create_task(cog.run_quiz(Channel({}), SimpleNamespace(id=GUILD_ID), [parse_question(_reply(), MEMORY, META)]))
    while not views:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert views[0].is_finished()


def test_game_model_attempts_count_against_the_server_cap(cog: GamesCog) -> None:
    cog.bot.rate_limiter = RateLimiter({"chat_server": LimitRule(max_requests=1, per_seconds=3600)})
    cog.bot.rate_limiter.hit("chat", 99, GUILD_ID)

    charge = cog._charge(10, GUILD_ID)

    assert charge is not None and charge() > 0, "the server's shared budget is spent, other members' games included"


@pytest.mark.asyncio
async def test_question_stream_yields_before_the_batch_finishes_and_deduplicates(
    cog: GamesCog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove fast replies are yielded first and only accepted questions go into history."""
    release = asyncio.Event()
    seen: list[str] = []
    histories: dict[str, tuple[str, ...]] = {}
    prefix = "A server memory mentioning alpha and beta"
    cog.bot.vector_manager.store.memories = [
        _memory(f"{prefix} {suffix}") for suffix in ("first", "slow", "same-answer", " FIRST ", "unique")
    ]

    async def write(orchestrator: Any, guild_id: str, memory: str, charge: Any, avoid: Sequence[str] = (), **_: Any) -> str:
        """Return competing duplicate questions and hold one reply on a barrier."""
        seen.append(memory.strip())
        tag = memory.split()[-1]
        histories[tag] = tuple(avoid)
        if tag == "slow":
            await release.wait()
        question = "題目" + {"slow": " FIRST ", "same-answer": "different"}.get(tag, tag)
        answer = "beta" if tag in ("slow", "unique") else "alpha"
        return _reply(question=question, options=[answer, "server", "memory", "mentioning"])

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)
    async with aclosing(cog.question_stream(FakeGuild(), 3)) as stream:
        assert (await asyncio.wait_for(anext(stream), timeout=1)).question == "題目first"
        release.set()
        assert [question.question async for question in stream] == ["題目unique"]
    assert len(seen) == 4
    assert histories["first"] == ()
    assert histories["unique"] == ("題目first",)


@pytest.mark.asyncio
async def test_quiz_feed_uses_origin_for_privacy_and_reports_unwritten_questions(cog: GamesCog) -> None:
    """Play a restricted origin memory in its thread and show a shortfall."""
    from cogs.games_lib.quiz import QuestionFeed

    async def produce() -> AsyncGenerator[QuizQuestion, None]:
        """Yield a memory from the origin and one from an unrelated restricted channel."""
        yield QuizQuestion("Origin question", ["a", "b", "c", "d"], 0, channel_id="501")
        yield QuizQuestion("Other channel", ["a", "b", "c", "d"], 0, channel_id="502")

    feed = QuestionFeed(produce(), target=3)
    channel = FakeChannel({})
    channel.id = 600
    cog._now = lambda: 100.0
    await cog.run_quiz(channel, FakeGuild(), feed, here=501)
    question, final = channel.sent
    assert "question_countdown|time=<t:100:R>" in question.embed.description
    assert "Origin question" in question.embed.description
    assert "final_short|count=1|total=3" in final.embed.description
    assert (feed.played, feed.target) == (1, 2)


class QuizButtonChannel(FakeChannel):
    """Expose active question messages so tests can press their real buttons."""

    def __init__(self) -> None:
        """Start with no automatic answers."""
        super().__init__({})
        self.questions: asyncio.Queue[FakeMessage] = asyncio.Queue()

    async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
        """Publish the question message to the test."""
        message = await super().send(content, embed, view, allowed_mentions)
        if hasattr(view, "round"):
            self.questions.put_nowait(message)
        return message

    async def press(self, message: FakeMessage, label: str, user_id: int) -> QuizResponse:
        """Dispatch a button click and return its interaction response."""
        button = next((item for item in message.view.children if item.label == label), None)
        assert button is not None, f"Missing quiz button {label!r}"
        interaction = _quiz_interaction(self)
        interaction.user.id = user_id
        await button.callback(interaction)
        return interaction.response


@pytest.mark.asyncio
@pytest.mark.parametrize(("skipper", "then_stop"), [(10, False), (12, False), (10, True)])
async def test_quiz_skip_checks_permission_and_scores_answers(cog: GamesCog, skipper: int, then_stop: bool) -> None:
    """Reject a stranger, then score an early close by the host or a moderator."""
    from cogs.games_lib.quiz import QuizSession

    channel = QuizButtonChannel()
    channel.permissions_for = lambda member: discord.Permissions(manage_threads=member.id == 12)
    cog.answer_seconds = 60
    cog._now = lambda: 100.0
    question = QuizQuestion("Question", ["a", "b", "c", "d"], 0, "500")
    async with asyncio.TaskGroup() as tasks:
        quiz = tasks.create_task(cog.run_quiz(channel, FakeGuild(), [question], session=QuizSession(host_id=10)))
        message = await asyncio.wait_for(channel.questions.get(), timeout=1)
        await channel.press(message, "A", 11)
        denied = await channel.press(message, "skip_button|", 11)
        assert denied.sent == ["skip_not_allowed|"] and denied.ephemeral == [True]
        assert not (await asyncio.wait((quiz,), timeout=0.02))[0]
        assert (await channel.press(message, "skip_button|", skipper)).deferred
        assert (await channel.press(message, "skip_button|", skipper)).deferred
        if then_stop:
            await channel.press(message, "stop_button|", 10)
        board = await asyncio.wait_for(quiz, timeout=1)
    assert board.totals == {11: points_for(0)}
    assert "✅ **A.** a" in message.edits[0][0].description
    assert channel.sent[-1].embed.title == ("stopped_title|" if then_stop else "final_title|")


@pytest.mark.asyncio
async def test_quiz_auto_advances_only_after_all_returning_players_answer(cog: GamesCog) -> None:
    """Wait out the first round and include previously incorrect players in the next round."""
    cog.answer_seconds = 0.2
    cog._now = lambda: 100.0

    class Channel(QuizButtonChannel):
        """Give round two a long timer so finishing it proves auto-advance."""

        async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
            """Increase the countdown after the first displayed question."""
            if self.sent:
                cog.answer_seconds = 60
            return await super().send(content, embed, view, allowed_mentions)

    channel = Channel()
    question = QuizQuestion("Question", ["a", "b", "c", "d"], 0, "500")
    async with asyncio.TaskGroup() as tasks:
        quiz = tasks.create_task(cog.run_quiz(channel, FakeGuild(), [question, question]))
        first = await asyncio.wait_for(channel.questions.get(), timeout=1)
        await channel.press(first, "A", 10)
        await channel.press(first, "B", 11)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(channel.questions.get(), timeout=0.02)
        second = await asyncio.wait_for(channel.questions.get(), timeout=1)
        await channel.press(second, "A", 10)
        await channel.press(second, "A", 12)
        assert not (await asyncio.wait((quiz,), timeout=0.02))[0]
        await channel.press(second, "A", 11)
        board = await asyncio.wait_for(quiz, timeout=1)
    assert board.totals == {10: 2 * points_for(0) + STREAK_POINTS, 11: points_for(0), 12: points_for(0)}


@pytest.mark.asyncio
async def test_stopping_a_question_reveals_the_answer_and_saves_only_completed_rounds(cog: GamesCog) -> None:
    """An answer submitted before Stop earns points only in a completed round."""
    from cogs.games_lib.quiz import QuizSession

    session = QuizSession(host_id=10)
    cog.answer_seconds = 60

    class Channel(FakeChannel):
        """Let the first round complete and press Stop during the second."""

        async def send(self, content: Any = None, embed: Any = None, view: Any = None, allowed_mentions: Any = None) -> FakeMessage:
            """Post the question and dispatch the stop button for the second round."""
            message = await super().send(content, embed, view, allowed_mentions)
            if len(self.sent) == 1:
                view.round.answer(11, 1, view.round.started_at)
                cog.answer_seconds = 0
            elif len(self.sent) == 2:
                cog.answer_seconds = 60
                button = next(item for item in view.children if item.label == "stop_button|")
                interaction = _quiz_interaction(self)
                await button.callback(interaction)
                await button.callback(_quiz_interaction(self))
            return message

    channel = Channel({10: lambda question: question.answer})
    question = QuizQuestion("Question", ["a", "b", "c", "d"], 0, "500")
    board = await asyncio.wait_for(cog.run_quiz(channel, FakeGuild(), [question, question], session=session), timeout=1)
    assert board.totals == {10: points_for(2)}
    assert cog.store.game_points(GUILD_ID) == [(10, points_for(2))]
    assert "✅ **A.** a" in channel.sent[1].edits[0][0].description
    assert channel.sent[-1].embed.title == "stopped_title|"
    assert channel.sent[-1].embed.description.startswith("stopped_by|user=<@10>")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["thread", "forbidden", "permissions"])
async def test_quiz_thread_reservation_and_creation_fallback(
    cog: GamesCog, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """Play in the new thread or explain why play stays in the origin."""
    thread = FakeChannel({})
    thread.id = 600

    class Origin(FakeChannel):
        """Discord text channel with a controllable thread-creation result."""

        def permissions_for(self, member: Any) -> discord.Permissions:
            """Return permissions with thread creation controlled by the test mode."""
            return discord.Permissions(
                view_channel=True, send_messages=True, embed_links=True, send_messages_in_threads=True,
                create_public_threads=mode != "permissions",
            )

        async def create_thread(self, *, name: str, auto_archive_duration: int, type: discord.ChannelType) -> FakeChannel:
            """Validate the thread request before simulating Discord's response."""
            assert "<@" not in name and len(name) <= 100
            assert auto_archive_duration == 60 and type == discord.ChannelType.public_thread
            if mode == "forbidden":
                raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "internal details")
            return thread

    origin = Origin({})
    monkeypatch.setattr(discord, "TextChannel", Origin)
    interaction = _quiz_interaction(origin)
    interaction.guild.me = SimpleNamespace(id=1)
    interaction.user.display_name = "<@10>" + "a" * 100

    async def write(orchestrator: Any, guild_id: str, memory: str, charge: Any, avoid: Sequence[str] = (), **_: Any) -> str:
        """Verify the playing channel is reserved before generation begins."""
        assert cog.limits.running == ({500, 600} if mode == "thread" else {500})
        return _reply()

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)
    await GamesCog.quiz.callback(cog, interaction)
    if mode == "thread":
        assert thread.sent_text == ["thread_intro|"]
        assert thread.sent and not origin.sent
    else:
        expected = "thread_failed|" if mode == "forbidden" else "thread_no_permission|permissions=perm_create_public_threads|"
        assert origin.sent and origin.sent_text == [expected]
    assert not cog._quizzes and not cog.limits.running and not cog.limits.hosts


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", [None, "administrator", "manage_guild", "manage_channels", "manage_threads"])
async def test_only_the_host_or_a_channel_moderator_can_stop(cog: GamesCog, permission: Optional[str]) -> None:
    """Apply the permission check at the invocation channel and preserve the first stopper."""
    from cogs.games_lib.quiz import QuizSession

    session = QuizSession(host_id=10)
    channel = FakeChannel({})
    channel.permissions_for = lambda member: discord.Permissions(**({permission: True} if permission else {}))
    interaction = _quiz_interaction(channel)
    interaction.user.id = 11
    await GamesCog.stop.callback(cog, interaction)
    assert interaction.response.sent == ["stop_none|"]
    cog._quizzes[channel.id] = session
    interaction.response = QuizResponse()
    await GamesCog.stop.callback(cog, interaction)
    if permission is None:
        assert interaction.response.sent == ["stop_not_allowed|"] and not session.stopped.is_set()
    else:
        assert session.stopped.is_set() and session.stopped_by == 11
    await GamesCog.stop.callback(cog, _quiz_interaction(channel))
    assert session.stopped_by == (11 if permission else 10)


# ------------------------------------------------------------------ stop, thread and play again for chain and song


class StopChannel(ChainChannel):
    """Takes ``view=`` like a real channel and hands back editable messages."""

    def __init__(self, cog: GamesCog, on_send: Any = None) -> None:
        super().__init__()
        self.cog = cog
        self.on_send = on_send
        self.views: list = []

    async def send(self, content: Any = None, embed: Any = None, allowed_mentions: Any = None, view: Any = None) -> FakeMessage:
        await super().send(content, embed, allowed_mentions)
        message = FakeMessage(embed, view)
        self.views.append(view)
        if self.on_send is not None:
            await self.on_send(self, content, embed, view)
        return message


async def _press_stop(view: Any, user_id: int = 10) -> Any:
    interaction = _quiz_interaction(view.cog.__dict__.get("_test_channel") or SimpleNamespace(id=1, permissions_for=lambda m: discord.Permissions()))
    interaction.user.id = user_id
    button = next(item for item in view.children if item.label == "stop_button|")
    await button.callback(interaction)
    return interaction


@pytest.mark.asyncio
async def test_a_word_chain_can_be_stopped_and_offers_play_again(cog: GamesCog, store: CommunityStore) -> None:
    from cogs.games_lib.discord_quiz import QuizAgainView
    from cogs.games_lib.quiz import QuizSession

    session = QuizSession(host_id=10, game="chain")
    cog.chain_idle_seconds = 60

    async def on_send(channel: Any, content: Any, embed: Any, view: Any) -> None:
        if content and content.startswith("chain_first") and not channel.pressed:
            channel.pressed = True
            asyncio.get_running_loop().call_later(0.05, lambda: asyncio.ensure_future(_press_stop(view)))

    channel = StopChannel(cog, on_send)
    channel.pressed = False
    guild = SimpleNamespace(id=GUILD_ID)
    replay = QuizAgainView(cog, guild, channel, 5, None, False, game="chain")
    chain = await asyncio.wait_for(
        cog.run_chain(channel, guild, WordChain("蘋果"), 10, session=session, replay=replay), timeout=2
    )

    assert session.stopped.is_set() and session.stopped_by == 10
    result = channel.sent[-1]
    assert result.title == "stopped_title_game|game=name_chain|"
    assert result.description.startswith("stopped_by|user=<@10>")
    assert channel.views[-1] is replay and replay in cog._quiz_replays
    assert chain.words == ["蘋果"] and cog._chains == {}
    replay.close()


@pytest.mark.asyncio
async def test_guess_the_song_stops_without_scoring_the_round_in_progress(cog: GamesCog, store: CommunityStore) -> None:
    from cogs.games_lib.discord_quiz import QuizAgainView
    from cogs.games_lib.quiz import QuizSession

    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "https://youtu.be/a"},
                       "c": {"title": TITLE_JP, "duration": 30, "url": "https://youtu.be/c"}})
    cog.clip_seconds, cog.guess_seconds = 30, 60
    session = QuizSession(host_id=10, game="guess_song")

    async def on_send(channel: Any, content: Any, embed: Any, view: Any) -> None:
        if view is not None and not channel.pressed:
            channel.pressed = True
            asyncio.get_running_loop().call_later(0.05, lambda: asyncio.ensure_future(_press_stop(view)))

    channel = StopChannel(cog, on_send)
    channel.pressed = False
    voice, guild = FakeVoiceClient(), _song_guild()
    replay = QuizAgainView(cog, guild, channel, 2, None, False, game="guess_song")

    board = await asyncio.wait_for(
        cog.run_song_game(channel, guild, voice, music, [("a", TITLE_EN), ("c", TITLE_JP)], 2, SimpleNamespace(id=1),
                          session=session, replay=replay),
        timeout=2,
    )

    assert board.totals == {} and [video for video, _, _ in music.sources] == ["a"]
    assert voice.playing is False
    answer = [e for e in channel.sent if getattr(e, "title", None) == "song_round_title|number=1|total=2"][-1]
    assert {f.name: f.value for f in answer.fields}["result|"] == "round_stopped|"
    assert channel.sent[-1].title == "stopped_title_game|game=name_guess_song|"
    assert channel.sent[-1].description.startswith("stopped_by|user=<@10>")
    assert channel.views[-1] is replay
    replay.close()


@pytest.mark.asyncio
async def test_play_again_starts_the_same_game_for_whoever_presses_it(cog: GamesCog) -> None:
    from cogs.games_lib.discord_quiz import QuizAgainView

    calls: list = []

    async def start_game(game: str, guild: Any, channel: Any, host: Any, rounds: int = 5, **options: Any) -> Any:
        calls.append((game, host.id, rounds, options))
        return None

    cog.start_game = start_game  # type: ignore[method-assign]
    for game, rounds in (("chain", 5), ("guess_song", 7)):
        view = QuizAgainView(cog, SimpleNamespace(id=GUILD_ID), SimpleNamespace(id=1), rounds, None, False, game=game, homophones=True)
        interaction = _quiz_interaction(SimpleNamespace(id=1))
        interaction.user.id = 33
        interaction.response = SimpleNamespace(defer=_async_noop)
        await view.children[0].callback(interaction)
        assert view.done
    assert calls[0][:2] == ("chain", 33) and calls[0][3]["homophones"] is True
    assert calls[1][:3] == ("guess_song", 33, 7)


async def _async_noop(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_a_word_chain_plays_in_its_own_thread_and_frees_everything(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    from cogs.games_lib.quiz import QuizSession

    thread = StopChannel(cog)
    thread.id = 601

    class Origin(StopChannel):
        def permissions_for(self, member: Any) -> discord.Permissions:
            return discord.Permissions(view_channel=True, send_messages=True, embed_links=True,
                                       send_messages_in_threads=True, create_public_threads=True)

        async def create_thread(self, *, name: str, auto_archive_duration: int, type: Any) -> Any:
            return thread

    origin = Origin(cog)
    monkeypatch.setattr(discord, "TextChannel", Origin)
    seen: dict = {}

    async def run_chain(channel: Any, guild: Any, chain: Any, host_id: Any = None, *, session: Any = None, replay: Any = None) -> Any:
        seen.update(channel=channel, running=set(cog.limits.running), sessions=set(cog._quizzes), session=session)
        replay.close()

    monkeypatch.setattr(cog, "run_chain", run_chain)
    host = SimpleNamespace(id=10, mention="<@10>", display_name="Host")
    session = QuizSession(10, game="chain")
    cog._claim_at(origin.id, host.id)
    cog._quizzes[origin.id] = session

    async def announce(text: str, **kwargs: Any) -> None:
        origin.sent.append(text)

    await cog._play_chain(FakeGuild(), origin, host, False, announce)

    assert seen["channel"] is thread and seen["running"] == {origin.id, 601} and seen["sessions"] == {origin.id, 601}
    assert thread.sent[0] == "thread_intro_chain|"
    assert not cog._quizzes and not cog.limits.running and not cog.limits.hosts

# ------------------------------------------------------------------ accuracy, streaks, early close, weekly board
def _round(answers: dict) -> QuizRound:
    question = QuizQuestion(question="q", options=["a", "b", "c", "d"], answer=0)
    quiz_round = QuizRound(question=question, started_at=0.0)
    for user_id, option in answers.items():
        quiz_round.answer(user_id, option, 1.0)
    return quiz_round


def test_accuracy_is_the_share_of_correct_answers() -> None:
    assert _round({}).accuracy() is None
    assert _round({1: 0, 2: 1, 3: 0, 4: 2}).accuracy() == 50


def test_consecutive_correct_answers_add_a_capped_bonus_and_a_miss_resets_it() -> None:
    board = QuizScoreboard()
    gains = [board.record(_round({1: 0}))[1] for _ in range(STREAK_CAP + 2)]
    base = points_for(1)
    assert gains == [base + STREAK_POINTS * min(i, STREAK_CAP) for i in range(STREAK_CAP + 2)]
    board.record(_round({1: 1}))
    assert board.streaks[1] == 0 and board.best_streaks[1] == STREAK_CAP + 2
    board.record(_round({}))  # not answering also resets, and nobody else is scored
    assert board.record(_round({1: 0}))[1] == base


def test_mvp_is_the_top_scorer_and_none_when_nobody_scored() -> None:
    board = QuizScoreboard()
    assert board.mvp() is None
    board.record(_round({1: 1, 2: 0}))
    assert board.mvp() == 2


def test_the_weekly_quiz_ranking_skips_games_from_non_public_channels(store: CommunityStore) -> None:
    store.add_game_scores(GUILD_ID, "quiz", {1: 100}, 10.0)
    store.add_game_scores(GUILD_ID, "quiz", {2: 900}, 11.0, public=False)
    store.add_game_scores(GUILD_ID, "chain", {3: 500}, 12.0)
    assert store.game_points(GUILD_ID, game="quiz", public_only=True) == [(1, 100)]
    assert store.game_points(GUILD_ID, game="quiz") == [(2, 900), (1, 100)]


# ------------------------------------------------------------------ topic and member


class TopicGuild(FakeGuild):
    """FakeGuild with members: 7 is a normal member, 13 opted out (see the ``cog`` fixture), 99 is a bot."""

    def __init__(self) -> None:
        self.members = [
            SimpleNamespace(id=7, display_name="小明", global_name=None, name="ming", bot=False),
            SimpleNamespace(id=13, display_name="隱藏者", global_name=None, name="hidden", bot=False),
            SimpleNamespace(id=99, display_name="機器豬", global_name=None, name="bot", bot=True),
        ]

    def get_member(self, member_id: int) -> Any:
        return next((member for member in self.members if member.id == member_id), None)


class SearchStore(FakeVectorStore):
    def __init__(self, memories: list) -> None:
        super().__init__(memories)
        self.searches: list = []

    async def sample_memories(self, guild_id: str, limit: int, channel_id: Any = None, since: Any = None, user_id: Any = None) -> list:
        self.calls.append((guild_id, limit, channel_id, since, user_id))
        return self.memories[:limit]

    async def search(self, vector_query: Any = None, keyword_query: Any = None, user_id: Any = None, channel_id: Any = None, guild_id: Any = None, vector_k: Any = None, keyword_k: Any = None) -> list:
        self.searches.append((vector_query, keyword_query, user_id, channel_id, guild_id))
        self.ks = (vector_k, keyword_k)
        return self.memories


async def _write_capture(seen: list, monkeypatch: pytest.MonkeyPatch) -> None:
    async def write(orchestrator: Any, guild_id: str, memory_text: str, charge: Any = None, avoid: Sequence[str] = (), **kwargs: Any) -> str:
        seen.append(kwargs.get("focus"))
        return _reply()

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)


@pytest.mark.asyncio
async def test_a_free_text_topic_searches_memories_and_reaches_the_writer(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    cog.bot.vector_manager = SimpleNamespace(store=SearchStore([_memory(MEMORY)]))
    seen: list = []
    await _write_capture(seen, monkeypatch)

    questions = await cog.make_questions(TopicGuild(), 1, topic="  拉麵 `店`\n<@7> ")

    assert len(questions) == 1
    assert cog.bot.vector_manager.store.searches == [("拉麵 店", "拉麵 店", None, None, str(GUILD_ID))]
    assert seen == ["topic: 拉麵 店"]
    # Ask for as many candidates as a normal quiz samples, not the chat-sized default of 5 + 3.
    assert cog.bot.vector_manager.store.ks == (3, 3)


@pytest.mark.asyncio
async def test_a_member_topic_only_uses_memories_that_member_took_part_in(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    cog.bot.vector_manager = SimpleNamespace(store=SearchStore([_memory(MEMORY)]))
    seen: list = []
    await _write_capture(seen, monkeypatch)

    questions = await cog.make_questions(TopicGuild(), 1, member_id=7)

    assert len(questions) == 1
    assert cog.bot.vector_manager.store.calls[0][-1] == "7"
    assert seen == ["questions about the member named 小明"]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_id", [13, 99, 12345])
async def test_hidden_bot_and_unknown_members_cannot_be_a_topic(cog: GamesCog, monkeypatch: pytest.MonkeyPatch, member_id: int) -> None:
    store = SearchStore([_memory(MEMORY)])
    cog.bot.vector_manager = SimpleNamespace(store=store)
    seen: list = []
    await _write_capture(seen, monkeypatch)

    assert await cog.make_questions(TopicGuild(), 1, member_id=member_id) == []
    assert not store.calls and not seen
    assert cog.quiz_subject_problem(TopicGuild(), member_id) == cog._t(GUILD_ID, "topic_member_unavailable")


@pytest.mark.asyncio
async def test_a_topic_naming_a_hidden_member_gives_no_questions(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SearchStore([_memory(MEMORY)])
    cog.bot.vector_manager = SimpleNamespace(store=store)
    seen: list = []
    await _write_capture(seen, monkeypatch)

    assert await cog.make_questions(TopicGuild(), 1, topic="隱藏者 的事") == []
    assert not store.searches and not seen


@pytest.mark.asyncio
async def test_a_topic_without_matching_memories_does_not_fall_back_to_random_ones(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SearchStore([])
    cog.bot.vector_manager = SimpleNamespace(store=store)
    seen: list = []
    await _write_capture(seen, monkeypatch)

    assert await cog.make_questions(TopicGuild(), 3, topic="不存在的東西") == []
    assert store.searches and not store.calls


@pytest.mark.asyncio
async def test_a_rejected_reply_is_retried_once_on_the_same_memory(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    cog.bot.vector_manager = SimpleNamespace(store=SearchStore([_memory(MEMORY)]))
    replies = ["not json", _reply()]

    async def write(orchestrator: Any, guild_id: str, memory_text: str, charge: Any = None, **kwargs: Any) -> str:
        return replies.pop(0)

    monkeypatch.setitem(GamesCog.make_questions.__globals__, "write_question", write)

    questions = await cog.make_questions(TopicGuild(), 1)

    assert len(questions) == 1 and not replies


@pytest.mark.asyncio
async def test_guess_the_song_downloads_a_clip_when_streaming_fails(cog: GamesCog) -> None:
    music = FakeMusic({})

    async def stream_fails(url: str, ctx: Any) -> tuple:
        return None, None

    async def download(url: str, folder: str, ctx: Any) -> tuple:
        video_id = url.rsplit("=", 1)[1]
        return {"title": TITLE_EN, "duration": 200, "url": "https://youtu.be/a", "video_id": video_id, "file_path": f"{folder}/{video_id}.mp3"}, None

    music.youtube = SimpleNamespace(resolve_stream=stream_fails, download_audio=download)
    cog.clip_seconds, cog.guess_seconds = 0.05, 0.1
    channel = GuessChannel(cog, [])

    await cog.run_song_game(channel, _song_guild(), FakeVoiceClient(), music, [("a", TITLE_EN)], 1, SimpleNamespace(id=1))

    assert [video for video, _, _ in music.sources] == ["a"]
    assert music.deleted == ["downloads/a.mp3"]


@pytest.mark.asyncio
async def test_guess_the_song_says_so_when_no_song_can_be_loaded(cog: GamesCog) -> None:
    music = FakeMusic({})
    channel = GuessChannel(cog, [])

    await cog.run_song_game(channel, _song_guild(), FakeVoiceClient(), music, [("a", "A"), ("b", "B")], 1, SimpleNamespace(id=1))

    assert music.downloads == ["a", "b"] and not music.sources
    assert "song_no_clips|" in channel.sent


@pytest.mark.asyncio
async def test_the_song_round_shows_a_countdown_and_details_without_naming_the_song(cog: GamesCog) -> None:
    song = {"title": TITLE_EN, "duration": 3725, "author": "Ed", "views": 1234567}
    host = SimpleNamespace(mention="<@1>")

    question = cog.song_round_embed(GUILD_ID, 1, 3, song, host)
    answer = cog.song_answer_embed(GUILD_ID, 1, 3, song, GuessRound(TITLE_EN, 0.0), QuizScoreboard())

    assert "<t:" in question.description and ":R>" in question.description
    assert {f.value for f in question.fields} >= {"1:02:05", "<@1>"}
    assert question.footer.text.startswith("song_round_footer|")
    assert TITLE_EN not in question.description + "".join(f.value for f in question.fields)
    info = {f.name: f.value for f in answer.fields}["song_info|"]
    assert info == "Ed · 1:02:05 · song_views|views=1,234,567"


# ------------------------------------------------------------------ guess the song only uses songs everyone could hear


class PlaceChannel:
    """A channel by what ``@everyone`` may do in it."""

    def __init__(
        self, channel_id: int, *, read: bool = True, connect: Optional[bool] = None, nsfw: bool = False,
        parent: Any = None, kind: Any = None, denied: Optional[str] = None,
    ) -> None:
        self.id, self.read, self.connect, self.nsfw, self.parent = channel_id, read, connect, nsfw, parent
        self.type = kind or (discord.ChannelType.voice if connect is not None else discord.ChannelType.text)
        self.guild = SimpleNamespace(default_role="everyone")
        self.overwrites = {7: discord.PermissionOverwrite(**{denied: False})} if denied else {}

    def permissions_for(self, role: Any) -> Any:
        return SimpleNamespace(view_channel=self.read, read_message_history=self.read, connect=bool(self.connect))

    def is_nsfw(self) -> bool:
        return self.nsfw


TEXT, VOICE, PRIVATE_TEXT = 1, 2, 3
BAD_PLACES = {
    "private_text": (PRIVATE_TEXT, VOICE),
    "nsfw_text": (4, VOICE),
    "thread_of_nsfw": (5, VOICE),
    "private_thread": (6, VOICE),
    "role_denied_text": (7, VOICE),
    "deleted_text": (99, VOICE),
    "no_connect_voice": (TEXT, 8),
    "role_denied_voice": (TEXT, 9),
    "nsfw_voice": (TEXT, 10),
    "private_voice": (TEXT, 11),
    "deleted_voice": (TEXT, 98),
    "no_text": (None, VOICE),
    "no_voice": (TEXT, None),
}


def _places() -> dict:
    channels = [
        PlaceChannel(TEXT), PlaceChannel(VOICE, connect=True), PlaceChannel(PRIVATE_TEXT, read=False),
        PlaceChannel(4, nsfw=True),
        PlaceChannel(5, parent=PlaceChannel(4, nsfw=True), kind=discord.ChannelType.public_thread),
        PlaceChannel(6, parent=PlaceChannel(TEXT), kind=discord.ChannelType.private_thread),
        PlaceChannel(7, denied="read_message_history"), PlaceChannel(8, connect=False),
        PlaceChannel(9, connect=True, denied="connect"), PlaceChannel(10, connect=True, nsfw=True),
        PlaceChannel(11, connect=True, read=False),
    ]
    return {channel.id: channel for channel in channels}


def _play_log(tmp_path: Path, *plays: tuple) -> Any:
    """``(video_id, requester, text_channel_id, voice_channel_id)`` plays in a real play log."""
    from cogs.music_lib.taste_store import TasteStore

    taste = TasteStore(tmp_path / "taste.db")
    for video_id, requester, text_id, voice_id in plays:
        taste.add_play_event(
            GUILD_ID, video_id, video_id.upper(), requester_id=requester, autoplay=False,
            text_channel_id=text_id, voice_channel_id=voice_id,
        )
    return SimpleNamespace(_taste_store=taste)


@pytest.mark.asyncio
async def test_the_song_pool_leaves_out_what_not_everyone_could_hear(cog: GamesCog, tmp_path: Path) -> None:
    guild = SimpleNamespace(id=GUILD_ID, get_channel=_places().get)
    music = _play_log(
        tmp_path,
        ("ok", 11, TEXT, VOICE),
        ("hidden", 13, TEXT, VOICE),  # 13 opted out (see the ``cog`` fixture)
        ("here", 11, PRIVATE_TEXT, VOICE),
        *((name, 11, text, voice) for name, (text, voice) in BAD_PLACES.items() if name != "private_text"),
    )

    assert await cog.song_pool(guild, music, TEXT) == [("ok", "OK")]
    # A game in a private channel may also use what was asked for there.
    assert sorted(await cog.song_pool(guild, music, PRIVATE_TEXT)) == [("here", "HERE"), ("ok", "OK")]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["log", "optouts"])
async def test_no_song_game_when_the_log_or_optouts_cannot_be_read(
    cog: GamesCog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    def fail(*args: Any) -> Any:
        raise OSError("locked")

    music = _play_log(tmp_path, *((name, 11, TEXT, VOICE) for name in "abc"))
    music.youtube, music.queue_manager = object(), SimpleNamespace(is_queue_empty=lambda guild_id: True)
    if broken == "log":
        monkeypatch.setattr(music._taste_store, "plays_with_places", fail)
    else:
        monkeypatch.setattr(cog.store, "read_optouts", fail)
    cog.bot.get_cog = lambda name: music if name == "YTMusic" else None
    guild = SimpleNamespace(id=GUILD_ID, get_channel=_places().get, voice_client=None)
    host = SimpleNamespace(id=1, voice=SimpleNamespace(channel=object()))

    assert await cog._song_problem(guild, SimpleNamespace(id=TEXT), host) == ("song_unchecked|", [])


@pytest.mark.asyncio
async def test_too_few_public_songs_is_explained(cog: GamesCog, tmp_path: Path) -> None:
    music = _play_log(tmp_path, ("a", 11, TEXT, VOICE), ("b", 11, TEXT, VOICE), ("c", 11, None, None))
    music.youtube, music.queue_manager = object(), SimpleNamespace(is_queue_empty=lambda guild_id: True)
    cog.bot.get_cog = lambda name: music if name == "YTMusic" else None
    guild = SimpleNamespace(id=GUILD_ID, get_channel=_places().get, voice_client=None)
    host = SimpleNamespace(id=1, voice=SimpleNamespace(channel=object()))

    assert await cog._song_problem(guild, SimpleNamespace(id=TEXT), host) == ("song_not_enough|count=3", [])


class NamedSongChannel(GuessChannel):
    """Runs ``on_question`` when a round's question is posted."""

    def __init__(self, cog: GamesCog, on_question: Any = None) -> None:
        super().__init__(cog, [])
        self.on_question = on_question

    async def send(self, content: Any = None, embed: Any = None, allowed_mentions: Any = None) -> None:
        await super().send(content, embed, allowed_mentions)
        if self.on_question and embed is not None and embed.description.startswith("song_round|"):
            self.on_question()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["private", "optout"])
async def test_a_song_no_longer_allowed_is_not_named_or_played(
    cog: GamesCog, store: CommunityStore, tmp_path: Path, change: str
) -> None:
    places = _places()
    guild = SimpleNamespace(id=GUILD_ID, get_channel=places.get)
    log = _play_log(tmp_path, ("a", 11, TEXT, VOICE))
    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "https://youtu.be/a"}})
    music._taste_store = log._taste_store
    cog.clip_seconds, cog.guess_seconds = 0.01, 0.02

    def restrict() -> None:
        if change == "private":
            places[TEXT].read = False
        else:
            store.set_optout(GUILD_ID, 11, True)

    # Restricted while the clip plays: the answer does not name the song.
    channel = NamedSongChannel(cog, restrict)
    await cog.run_song_game(channel, guild, FakeVoiceClient(), music, [("a", "A")], 1, SimpleNamespace(id=1))
    answers = [e for e in channel.sent if getattr(e, "title", None) and e.description == "song_withheld|"]
    assert len(answers) == 1 and "song_info|" not in {f.name for f in answers[0].fields}
    assert not any("Shape of You" in str(getattr(e, "description", e)) for e in channel.sent)

    # Restricted after the pool was read: no clip at all, and the reason is given.
    music.sources.clear()
    channel = NamedSongChannel(cog)
    await cog.run_song_game(channel, guild, FakeVoiceClient(), music, [("a", "A")], 1, SimpleNamespace(id=1))
    assert music.sources == [] and "song_not_enough|count=3" in channel.sent


@pytest.mark.asyncio
async def test_a_song_game_stops_when_songs_cannot_be_rechecked(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "u", "file_path": "downloads/a.mp3"}})
    channel = GuessChannel(cog, [])
    monkeypatch.setattr(cog, "_hidden_ids", lambda guild: None)

    await cog.run_song_game(channel, _song_guild(), FakeVoiceClient(), music, [("a", "A"), ("c", "C")], 2, SimpleNamespace(id=1))

    assert music.sources == [] and channel.sent[0] == "song_unchecked|"
    assert music.deleted == ["downloads/a.mp3"]


@pytest.mark.asyncio
async def test_a_game_in_a_thread_keeps_the_songs_of_the_channel_it_was_started_in(cog: GamesCog, tmp_path: Path) -> None:
    guild = SimpleNamespace(id=GUILD_ID, get_channel=_places().get)
    music = FakeMusic({"a": {"title": TITLE_EN, "duration": 200, "url": "u"}})
    music._taste_store = _play_log(tmp_path, ("a", 11, PRIVATE_TEXT, VOICE))._taste_store
    cog.clip_seconds, cog.guess_seconds = 0.01, 0.02

    await cog.run_song_game(
        NamedSongChannel(cog), guild, FakeVoiceClient(), music, [("a", "A")], 1, SimpleNamespace(id=1), here_id=PRIVATE_TEXT,
    )

    assert [video for video, _, _ in music.sources] == ["a"]


@pytest.mark.asyncio
async def test_the_song_game_checks_songs_for_the_origin_not_its_thread(cog: GamesCog, monkeypatch: pytest.MonkeyPatch) -> None:
    from cogs.games_lib.quiz import QuizSession

    seen: dict = {}

    async def enter(*args: Any) -> Any:
        return ChainChannel()  # the game's thread, with its own id

    async def run(*args: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    async def announce(text: str) -> None:
        return None

    monkeypatch.setattr(cog, "_enter_game_channel", enter)
    monkeypatch.setattr(cog, "run_song_game", run)
    cog.bot.get_cog = lambda name: FakeMusic({})
    origin = SimpleNamespace(id=12345)
    voice_channel = SimpleNamespace(mention="#voice")
    voice = FakeVoiceClient()
    voice.channel = voice_channel
    host = SimpleNamespace(id=1, mention="<@1>", voice=SimpleNamespace(channel=voice_channel))
    cog._quizzes[origin.id] = QuizSession(host.id, game="guess_song")

    await cog._play_song_game(SimpleNamespace(id=GUILD_ID, voice_client=voice), origin, host, [("a", "A")], 1, announce)

    assert seen["here_id"] == origin.id
