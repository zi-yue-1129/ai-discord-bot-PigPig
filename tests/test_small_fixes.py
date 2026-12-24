"""Schedule lookups, pausing a story, the /reminders list and expired restaurant cards."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any, List

import pytest

from cogs.schedule import events_covering, next_event, parse_query_time
from cogs.story.models import StoryInstance

# A Monday morning.
MONDAY = datetime(2026, 10, 26, 9, 30)
SCHEDULE = {
    "Monday": [{"time": "09:00-10:00", "description": "Math"}, {"time": "13:00-14:00", "description": "Art"}],
    "sunday": [{"time": "23:00-10:00", "description": "Night shift"}],
}


def test_events_going_on_at_a_time() -> None:
    assert events_covering(SCHEDULE, MONDAY) == [("23:00-10:00", "Night shift"), ("09:00-10:00", "Math")]
    assert events_covering(SCHEDULE, MONDAY.replace(hour=13, minute=0)) == [("13:00-14:00", "Art")]
    assert events_covering(SCHEDULE, MONDAY.replace(hour=14, minute=0)) == []
    assert events_covering(SCHEDULE, MONDAY, "sunday") == []


def test_the_next_event_may_be_on_a_later_day() -> None:
    assert next_event(SCHEDULE, MONDAY) == (0, "13:00-14:00", "Art")
    assert next_event(SCHEDULE, MONDAY.replace(hour=15)) == (6, "23:00-10:00", "Night shift")
    assert next_event({}, MONDAY) is None


def test_query_times() -> None:
    assert parse_query_time(None, MONDAY) == MONDAY
    assert parse_query_time("13:05", MONDAY) == MONDAY.replace(hour=13, minute=5)
    assert parse_query_time("2026-10-27 08:00", MONDAY) == datetime(2026, 10, 27, 8, 0)
    with pytest.raises(ValueError):
        parse_query_time("noon", MONDAY)


def test_a_paused_story_is_not_an_ended_one() -> None:
    story = StoryInstance(
        channel_id=1, guild_id=2, world_name="w", current_date=None, current_time=None, current_location=""
    )
    story.pause()
    assert (story.is_active, story.is_paused) == (False, True)
    story.resume()
    assert (story.is_active, story.is_paused) == (True, False)
    story.pause()
    story.end()
    assert (story.is_active, story.is_paused) == (False, False)


@pytest.mark.asyncio
async def test_a_long_reminder_list_is_split_and_keeps_every_id(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from cogs import remind

    monkeypatch.setattr(remind, "REMINDER_DB_PATH", str(tmp_path / "r.db"))
    cog = remind.ReminderCog.__new__(remind.ReminderCog)
    items = [
        SimpleNamespace(id=n, due_at=0, message="x" * 3000, creator_id=5, repeat="none") for n in range(1, 21)
    ]
    cog.store = SimpleNamespace(list_for_creator=lambda user: items, list_from_others=lambda user: [])
    cog.lang_manager = SimpleNamespace(
        translate=lambda guild, *keys, **kw: f"#{kw['id']} {kw['message']}" if keys[-1] == "list_item" else keys[-1]
    )
    sent: List[str] = []

    async def send(text: str, **kwargs: Any) -> None:
        sent.append(text)

    interaction = SimpleNamespace(
        guild_id=1, user=SimpleNamespace(id=5),
        response=SimpleNamespace(send_message=send), followup=SimpleNamespace(send=send),
    )
    await remind.ReminderCog.reminders.callback(cog, interaction)

    assert len(sent) > 1 and all(len(chunk) <= 2000 for chunk in sent)
    assert all(f"#{n} " in "\n".join(sent) for n in range(1, 21))


@pytest.mark.asyncio
async def test_an_expired_restaurant_card_greys_out_its_buttons() -> None:
    from cogs.eat.views import EatBrowseView

    edits: List[Any] = []

    async def edit(**kwargs: Any) -> None:
        edits.append(kwargs["view"])

    view = EatBrowseView(results=[{"name": "A"}], keyword="k", db=None, discord_id="1", provider=None)
    view.message = SimpleNamespace(edit=edit)
    await view.on_timeout()

    assert edits == [view] and all(child.disabled for child in view.children)

    replaced = EatBrowseView(results=[{"name": "A"}], keyword="k", db=None, discord_id="1", provider=None)
    view.hand_over(replaced)
    assert replaced.message is view.message and view.is_finished()
