"""Story mode with a real database: turns, starting, webhooks and limits (review 2026-12-23)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import discord
import pytest

GUILD_ID = 42
CHANNEL_ID = 500
BOT_ID = 1


class _Language:
    def translate(self, guild_id: str, *keys: str, **kwargs: Any) -> str:
        return keys[-1]

    def get_server_lang(self, guild_id: str) -> str:
        return "zh_TW"


class _NoTyping:
    def __init__(self, channel: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Channel(discord.TextChannel):
    """A text channel that records what is posted in it."""

    def __init__(self, history: Optional[List[Any]] = None) -> None:
        self.id = CHANNEL_ID
        self.guild = SimpleNamespace(id=GUILD_ID)
        self.embeds: List[discord.Embed] = []
        self.messages = history or []

    async def send(self, content: Any = None, **kwargs: Any) -> None:
        embed = kwargs["embed"]
        assert len(embed) <= 6000 and len(embed.description or "") <= 4096
        assert all(0 < len(field.value) <= 1024 for field in embed.fields)
        self.embeds.append(embed)

    def history(self, limit: int) -> Any:
        async def newest_first() -> Any:
            for message in reversed(self.messages):
                yield message

        return newest_first()


class _Story:
    """A real StoryManager on a scratch database; ``answers`` are what the models return, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        import cogs.story.manager as module
        from cogs.story.models import StoryWorld

        monkeypatch.chdir(tmp_path)
        self.answers: List[Any] = []
        self.payloads: List[Any] = []
        self.meanwhile: Any = None
        self.charged: List[int] = []
        self.wait = 0.0
        story = self

        class Agent:
            async def ainvoke(self, payload: Any) -> Any:
                story.payloads.append(payload["messages"])
                if story.meanwhile is not None:
                    story.meanwhile()
                return {"structured_response": story.answers.pop(0)}

        async def quiet(*args: Any, **kwargs: Any) -> None:
            return None

        monkeypatch.setattr(module, "SafeTyping", _NoTyping)
        monkeypatch.setattr(module, "ModelManager", lambda: SimpleNamespace(get_model=lambda *a, **k: ("m", None)))
        monkeypatch.setattr(module, "create_model_instance", lambda *a, **k: object())
        monkeypatch.setattr(module, "create_agent", lambda *a, **k: Agent())
        monkeypatch.setattr(module.func, "report_error", quiet)

        async def fetch_user(user_id: int) -> Any:
            return SimpleNamespace(display_name="玩家" * 5)

        def hit(bucket: str, user_id: int, guild_id: Any = None) -> float:
            self.charged.append(user_id)
            return self.wait

        self.channel = _Channel()
        self.manager = module.StoryManager(
            SimpleNamespace(
                user=SimpleNamespace(id=BOT_ID), get_cog=lambda name: _Language(), fetch_user=fetch_user, users=[],
                get_channel=lambda channel_id: self.channel, rate_limiter=SimpleNamespace(hit=hit),
            ),
            object(),
            SimpleNamespace(get_effective_full_prompt=lambda *a: "base prompt"),
        )
        self.manager.character_db.initialize()
        self.manager._initialized = True
        self.db = self.manager._get_db(GUILD_ID)
        self.db.save_world(StoryWorld(GUILD_ID, "w"))

    def begin(self, **changes: Any) -> None:
        from cogs.story.models import StoryInstance

        values = dict(
            channel_id=CHANNEL_ID, guild_id=GUILD_ID, world_name="w", current_date="Year 1203, Spring",
            current_time="dusk", current_location="洞窟",
        )
        self.db.save_story_instance(StoryInstance(**{**values, **changes}))

    def now(self) -> Any:
        return self.db.get_story_instance(CHANNEL_ID)

    def character(self, name: str = "Mira", webhook_url: Optional[str] = None) -> Any:
        from cogs.story.models import StoryCharacter

        character = StoryCharacter(name=name, description="d", guild_id=GUILD_ID, creator_id=9, webhook_url=webhook_url)
        self.manager.character_db.save_character(character)
        return character

    async def turn(self) -> List[str]:
        replies: List[str] = []

        async def reply(content: Any = None, **kwargs: Any) -> None:
            replies.append(content)

        await self.manager.process_story_message(SimpleNamespace(
            guild=SimpleNamespace(id=GUILD_ID), channel=self.channel, content="我撬鎖", reply=reply,
        ))
        return replies

    async def start(self, user_id: int = 7, world_name: str = "w") -> Dict[str, list]:
        """Start a story through the manager and capture the interaction responses."""
        seen: Dict[str, list] = {"followups": [], "edits": []}

        async def followup(content: Any = None, **kwargs: Any) -> None:
            seen["followups"].append(content)

        async def edit(**kwargs: Any) -> None:
            seen["edits"].append(kwargs)

        interaction = SimpleNamespace(
            guild_id=GUILD_ID, channel_id=CHANNEL_ID, guild=SimpleNamespace(id=GUILD_ID), channel=self.channel,
            user=SimpleNamespace(id=user_id), followup=SimpleNamespace(send=followup), edit_original_response=edit,
        )
        await self.manager.start_story(interaction, world_name, [], True, None, None, "酒館")
        return seen


@pytest.fixture
def story(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Story:
    return _Story(monkeypatch, tmp_path)


def _plan(action: str = "NARRATE", **changes: Any) -> Any:
    from cogs.story.models import GMActionPlan

    values: Dict[str, Any] = dict(
        action_type=action, event_title="t", event_summary="s", narration_content="門開了",
        state_update={"location": "塔頂", "date": "Year 1203, Summer", "time": "dawn"},
    )
    return GMActionPlan(**{**values, **changes})


def _speaks(name: str) -> dict:
    return {"speaker_name": name, "motivation": "m", "emotional_state": "calm"}


def _line() -> Any:
    from cogs.story.models import CharacterAction

    return CharacterAction(dialogue="你好", location="塔頂", date="d", time="t")


def test_the_storys_own_date_and_time_are_read_back(story: _Story) -> None:
    story.begin()
    assert (story.now().current_date, story.now().current_time) == ("Year 1203, Spring", "dusk")


@pytest.mark.asyncio
async def test_a_narrated_turn_moves_the_place_and_time(story: _Story) -> None:
    story.begin()
    story.answers = [_plan()]
    assert await story.turn() == []
    now = story.now()
    assert (now.current_location, now.current_date, now.current_time) == ("塔頂", "Year 1203, Summer", "dawn")
    assert story.channel.embeds[0].fields[0].value == "塔頂"


@pytest.mark.asyncio
async def test_ending_during_a_turn_stays_ended(story: _Story) -> None:
    story.begin()

    def end() -> None:
        instance = story.now()
        instance.end()
        story.manager.clear_dice_results(CHANNEL_ID)
        story.db.save_story_instance(instance)

    story.meanwhile, story.answers = end, [_plan()]
    assert await story.turn() == []
    assert story.now().is_active == 0 and story.channel.embeds == []
    assert story.now().current_location == "洞窟"


@pytest.mark.asyncio
@pytest.mark.parametrize("counter", [0, 19])  # with 19 the turn also writes a summary
async def test_buttons_pressed_during_a_turn_are_kept(story: _Story, counter: int) -> None:
    from cogs.story.models import StorySummary

    story.begin(message_counter=counter)
    story.channel.messages = [SimpleNamespace(author=SimpleNamespace(id=9), content="hi", embeds=[], webhook_id=None)]

    def press() -> None:
        instance = story.now()
        instance.pause()
        instance.narration_enabled = False
        instance.active_character_ids = ["new"]
        story.db.save_story_instance(instance)

    story.meanwhile, story.answers = press, [_plan(), StorySummary(summary="前情")]
    assert await story.turn() == []
    now = story.now()
    assert now.is_paused and not now.narration_enabled and now.active_character_ids == ["new"]
    assert now.current_location == "塔頂"
    assert (now.message_counter, now.summaries) == ((1, []) if counter == 0 else (0, ["前情"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("with_state", [False, True])
async def test_dialogue_without_characters_does_not_lose_the_turn(story: _Story, with_state: bool) -> None:
    """An unavailable speaker uses the narrator and persists the GM's state."""
    story.begin()
    changes = {} if with_state else {"state_update": None}
    story.answers = [_plan("DIALOGUE", dialogue_context=[_speaks("Nobody")], **changes)]
    assert await story.turn() == []
    assert [embed.description for embed in story.channel.embeds] == ["no_substitute"]
    assert story.now().message_counter == 1
    assert story.now().current_location == ("塔頂" if with_state else "洞窟")


@pytest.mark.asyncio
async def test_overlong_parts_still_fit_in_an_embed(story: _Story) -> None:
    from cogs.story.models import PlayerRelationship

    story.begin(current_location="遠" * 4000)
    character = story.character("N" * 50)
    for user_id in range(20):
        story.db.save_player_relationship(PlayerRelationship(CHANNEL_ID, character.character_id, user_id, "恨" * 200))
    story.answers = [_plan(narration_content="字" * 9000, state_update=None)]
    assert await story.turn() == []
    assert len(story.channel.embeds) == 1


@pytest.mark.asyncio
async def test_a_running_story_is_never_started_over(story: _Story) -> None:
    story.answers = [_plan()]
    first, second = await asyncio.gather(story.start(), story.start(8))  # two presses at once
    assert first["edits"] and not first["followups"]
    assert second["followups"] == ["story_already_active"] and story.charged == [7]
    instance = story.now()
    instance.pause()
    instance.summaries = ["前情"]
    story.db.save_story_instance(instance)
    assert (await story.start())["followups"] == ["story_paused_resume_first"]
    assert story.now().summaries == ["前情"] and story.answers == []


@pytest.mark.asyncio
async def test_a_stale_world_selection_cannot_invalidate_a_running_story(story: _Story) -> None:
    """A duplicate start from a stale panel cannot reset the active turn's generation."""
    story.begin()
    roll = story.manager.add_dice_result(CHANNEL_ID, "roll")
    generation = story.manager.dice_generation.get(CHANNEL_ID, 0)

    result = await story.start(world_name="deleted world")

    assert result["followups"] == ["story_already_active"]
    assert story.manager.dice_generation.get(CHANNEL_ID, 0) == generation
    assert story.manager.dice_results[CHANNEL_ID] == [roll]
    assert story.now().is_active


@pytest.mark.asyncio
async def test_starting_a_story_counts_as_a_chat_message(story: _Story) -> None:
    story.wait = 30.0
    assert (await story.start())["followups"] == ["rate_limited"]
    assert story.now() is None and story.payloads == []


@pytest.mark.asyncio
async def test_a_new_story_starts_without_the_old_relationships(story: _Story) -> None:
    from cogs.story.models import PlayerRelationship

    story.db.save_player_relationship(PlayerRelationship(CHANNEL_ID, "c", 3, "old friends"))
    story.db.save_player_relationship(PlayerRelationship(501, "c", 3, "elsewhere"))
    story.answers = [_plan()]
    await story.start()
    assert story.db.get_relationships_for_story(CHANNEL_ID) == []
    assert len(story.db.get_relationships_for_story(501)) == 1


@pytest.mark.asyncio
async def test_ending_while_the_first_scene_is_written_stays_ended(story: _Story) -> None:
    def end() -> None:
        instance = story.now()
        instance.end()
        story.manager.clear_dice_results(CHANNEL_ID)
        story.db.save_story_instance(instance)

    story.meanwhile, story.answers = end, [_plan()]
    await story.start()
    assert not story.now().is_active and story.channel.embeds == []


@pytest.mark.asyncio
@pytest.mark.parametrize("webhook_channel, through_webhook", [(CHANNEL_ID, 1), (999, 0)])
async def test_a_character_speaks_only_through_a_webhook_of_this_channel(
    story: _Story, monkeypatch: pytest.MonkeyPatch, webhook_channel: int, through_webhook: int
) -> None:
    posted: List[Any] = []

    async def fetch() -> Any:
        return SimpleNamespace(channel_id=webhook_channel)

    async def send(**kwargs: Any) -> None:
        posted.append(kwargs["embed"])

    monkeypatch.setattr(discord.Webhook, "from_url", lambda url, session: SimpleNamespace(fetch=fetch, send=send))
    character = story.character(webhook_url="https://discord.com/api/webhooks/77/token")
    story.begin(active_character_ids=[character.character_id])
    story.answers = [_plan("DIALOGUE", dialogue_context=[_speaks("Mira")]), _line()]
    assert await story.turn() == []
    assert (len(posted), len(story.channel.embeds)) == (through_webhook, 1 - through_webhook)


@pytest.mark.asyncio
async def test_slow_webhook_verification_falls_back_to_the_story_channel(
    story: _Story, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled webhook lookup cannot block a story turn."""
    from cogs.story import manager as module

    posted: List[Any] = []

    async def fetch() -> Any:
        await asyncio.sleep(0.05)
        return SimpleNamespace(channel_id=CHANNEL_ID)

    async def send(**kwargs: Any) -> None:
        posted.append(kwargs["embed"])

    monkeypatch.setattr(module, "WEBHOOK_REQUEST_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(discord.Webhook, "from_url", lambda url, session: SimpleNamespace(fetch=fetch, send=send))
    character = story.character(webhook_url="https://discord.com/api/webhooks/77/token")
    story.begin(active_character_ids=[character.character_id])
    story.answers = [_plan("DIALOGUE", dialogue_context=[_speaks("Mira")]), _line()]
    assert await story.turn() == []
    assert posted == [] and len(story.channel.embeds) == 1


@pytest.mark.asyncio
async def test_lines_spoken_through_a_character_webhook_are_in_the_history(story: _Story) -> None:
    character = story.character(webhook_url="https://discord.com/api/webhooks/77/token")
    story.begin(active_character_ids=[character.character_id])

    def said(author_id: int, text: str, webhook_id: Optional[int]) -> Any:
        return SimpleNamespace(
            author=SimpleNamespace(id=author_id, name="Mira"), content="", embeds=[discord.Embed(description=text)],
            webhook_id=webhook_id,
        )

    story.channel.messages = [said(77, "我是米拉", 77), said(88, "廣告", 88), said(BOT_ID, "旁白", None)]
    story.manager._send_story_response = lambda **kwargs: asyncio.sleep(0)
    story.answers = [_plan("DIALOGUE", dialogue_context=[_speaks("Mira")]), _line()]
    await story.turn()
    assert story.payloads[1][:-1] == [
        {"role": "assistant", "content": "Mira: 我是米拉"}, {"role": "assistant", "content": "旁白"},
    ]


async def _npc_view(story: _Story) -> Any:
    from cogs.story.ui.views import NPCSelectView

    interaction = SimpleNamespace(guild_id=GUILD_ID, user=SimpleNamespace(id=9))
    return await NPCSelectView.create(story.manager, interaction, CHANNEL_ID, "w", None, None, "酒館", "")


@pytest.mark.asyncio
async def test_the_preselected_narrator_counts_when_the_menu_is_untouched(story: _Story) -> None:
    view = await _npc_view(story)
    started: List[dict] = []

    async def start_story(**kwargs: Any) -> None:
        started.append(kwargs)

    async def defer(**kwargs: Any) -> None:
        return None

    story.manager.start_story = start_story
    await view.confirm_button.callback(SimpleNamespace(response=SimpleNamespace(defer=defer, is_done=lambda: True)))
    assert [(call["use_narrator"], call["character_ids"]) for call in started] == [(True, [])]


@pytest.mark.asyncio
async def test_the_character_menu_stays_within_discords_limit(story: _Story) -> None:
    from cogs.story.models import StoryCharacter

    for number in range(30):
        creator = 9 if number == 29 else 3
        story.manager.character_db.save_character(StoryCharacter(f"c{number}", "d", GUILD_ID, creator))
    options = (await _npc_view(story)).npc_select.options
    assert len(options) == 25 and options[1].label == "c29"  # the user's own come first
