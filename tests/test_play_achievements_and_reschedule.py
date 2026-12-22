"""Game and event achievements, and moving an event (with its entry in Discord's event list)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from cogs.community_lib.store import CommunityStore
from cogs.events_lib.store import GOING, MAYBE, OPEN, EventStore
from cogs.leaderboard import LeaderboardCog

NOW = 1_800_000_000.0


def test_attendance_counts_places_taken_and_events_others_joined(tmp_path: Any) -> None:
    store = EventStore(tmp_path / "events.db")

    def event(creator: int, starts: float, capacity: int, signups: List[tuple]) -> None:
        event_id = store.add(1, 2, creator, "t", starts, capacity, 15, NOW - 100)
        store.set_message(event_id, 1000 + event_id)
        for user_id, status in signups:
            store.sign_up(event_id, user_id, status, NOW - 50)

    event(10, NOW - 10, 2, [(10, GOING), (11, GOING), (12, GOING)])  # 12 is on the waiting list
    event(10, NOW - 10, 0, [(10, GOING), (11, MAYBE)])  # nobody else went: not "hosted"
    event(10, NOW + 10, 0, [(10, GOING), (12, GOING)])  # not started yet

    assert store.attendance(1, 11, NOW) == (1, 0)
    assert store.attendance(1, 12, NOW) == (0, 0)
    assert store.attendance(1, 10, NOW) == (0, 1)


def test_reschedule_makes_the_reminder_due_again(tmp_path: Any) -> None:
    store = EventStore(tmp_path / "events.db")
    event_id = store.add(1, 2, 10, "t", NOW + 100, 0, 15, NOW)
    store.mark_users_reminded(event_id, [10])
    store.mark_reminded(event_id)

    assert store.reschedule(event_id, NOW + 500, NOW)
    event = store.get(event_id)
    assert (event.status, event.starts_at, event.rescheduled_at) == (OPEN, NOW + 500, NOW)
    assert store.reminded_users(event_id) == []
    store.cancel(event_id)
    assert not store.reschedule(event_id, NOW + 900, NOW)


@pytest.mark.asyncio
async def test_older_games_are_recorded_quietly_and_this_games_achievement_announced(tmp_path: Any) -> None:
    community = CommunityStore(tmp_path / "community.db")
    community.update_settings(1, achievement_mode="reply")
    bot = SimpleNamespace(get_cog=lambda _: None)
    cog = LeaderboardCog(bot, community)
    cog._now = lambda: NOW
    announced: List[List[str]] = []

    async def announce(guild: Any, member: Any, unlocked: List[Any], **_: Any) -> None:
        announced.append([achievement.id for achievement in unlocked])

    cog._announce = announce
    guild, channel = SimpleNamespace(id=1), object()
    member = SimpleNamespace(id=10, mention="<@10>")
    for _ in range(10):
        community.add_game_scores(1, "quiz", {10: 5}, NOW)

    new = await cog.check_play_achievements(guild, member, channel=channel, just_played="quiz")

    # game_first was earned long ago (quiet); quiz_10 was completed by the game that just ended.
    assert set(new) == {"game_first", "quiz_10"}
    assert announced == [["quiz_10"]]
