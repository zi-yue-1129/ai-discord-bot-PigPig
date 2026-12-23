"""Reminders: what "when" means, long texts, daylight saving and cancelling (review 2026-12-23)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional
from zoneinfo import ZoneInfo

import pytest

from cogs.remind_lib.store import ReminderStore, next_occurrence
from cogs.remind_lib.timewords import parse_time_words

NOW = datetime(2026, 12, 23, 17, 30)
NEW_YORK = ZoneInfo("America/New_York")


class _Language:
    def translate(self, guild_id: str, *keys: str, **kwargs: Any) -> str:
        return f"{keys[-1]} {kwargs.get('user', '')} {kwargs.get('message', '')}"


def _cog(zone: Optional[str] = "Asia/Taipei", now: datetime = NOW, path: Optional[Path] = None) -> Any:
    from cogs.remind import ReminderCog

    community = SimpleNamespace(store=SimpleNamespace(read_settings=lambda guild_id: SimpleNamespace(timezone=zone)))
    cog = ReminderCog(SimpleNamespace(get_cog=lambda name: community if name == "CommunityCog" else None))
    timestamp = now.replace(tzinfo=ZoneInfo(zone)).timestamp()
    cog._now = lambda: timestamp
    cog.lang_manager = _Language()
    if path is not None:
        cog.store = ReminderStore(path / "reminders.db")
    return cog


@pytest.mark.parametrize("text, minutes", [
    ("1.5小時後", 90), ("2.5小時後", 150), ("1小時30分", 90), ("1小時30", 90), ("1小時30分鐘後", 90),
])
def test_decimals_and_mixed_units_are_read_in_full(text: str, minutes: int) -> None:
    assert parse_time_words(text, NOW) == timedelta(minutes=minutes)


@pytest.mark.parametrize("text, moment", [
    ("25日", datetime(2026, 12, 25, 17, 30)),
    ("25號早上8點", datetime(2026, 12, 25, 8, 0)),
    ("20日", datetime(2027, 1, 20, 17, 30)),
    ("本月25日", datetime(2026, 12, 25, 17, 30)),
])
def test_a_bare_day_of_the_month(text: str, moment: datetime) -> None:
    assert parse_time_words(text, NOW) == moment


def test_a_bare_day_skips_months_without_it() -> None:
    assert parse_time_words("31日", datetime(2027, 2, 1, 9, 0)) == datetime(2027, 3, 31, 9, 0)


@pytest.mark.parametrize("text", ["10分鐘前", "2 天後 下午3點", "32日", "3日間", "", "x" * 500])
def test_text_only_partly_understood_is_refused(text: str) -> None:
    assert _cog().parse_time(text, "42") is None


@pytest.mark.parametrize("text, length", [
    ("10 分鐘", timedelta(minutes=10)), ("2 天", timedelta(days=2)), ("1.5 hours", timedelta(minutes=90)),
    ("in 1 hour and 30 minutes", timedelta(minutes=90)), ("1h30m", timedelta(minutes=90)), ("in an hour", timedelta(hours=1)),
])
def test_plain_lengths_are_still_read(text: str, length: timedelta) -> None:
    cog = _cog()
    assert cog.parse_time(text, "42").timestamp() - cog._now() == length.total_seconds()


def test_a_huge_time_text_never_reaches_dateparser(monkeypatch: pytest.MonkeyPatch) -> None:
    import cogs.remind as remind_module

    monkeypatch.setattr(remind_module.dateparser, "parse", lambda *a, **k: pytest.fail("too long to parse"))
    assert _cog().parse_time("1 " * 3000, "42") is None


def test_the_command_caps_both_texts() -> None:
    from cogs.remind import MAX_MESSAGE_CHARS, MAX_TIME_CHARS, ReminderCog

    limits = {p.name: p.max_value for p in ReminderCog.remind.parameters}
    assert (limits["time"], limits["message"]) == (MAX_TIME_CHARS, MAX_MESSAGE_CHARS)


@pytest.mark.parametrize("text", ["in 2 hours", "2 hours", "120 minutes"])
def test_english_lengths_ignore_a_clock_change(text: str) -> None:
    cog = _cog("America/New_York", datetime(2027, 3, 14, 1, 0))  # clocks jump at 02:00
    assert cog.parse_time(text, "42").timestamp() == cog._now() + 7200


def test_one_day_keeps_the_clock_time() -> None:
    cog = _cog("America/New_York", datetime(2027, 3, 13, 9, 0))
    assert cog.parse_time("1 day", "42") == datetime(2027, 3, 14, 9, 0, tzinfo=NEW_YORK)


def test_a_repeating_reminder_keeps_its_clock_time_across_daylight_saving() -> None:
    first = datetime(2027, 3, 12, 9, 0, tzinfo=NEW_YORK).timestamp()
    when = first
    for day in range(13, 20):
        when = next_occurrence(first, "daily", when, NEW_YORK)
        assert datetime.fromtimestamp(when, NEW_YORK).replace(tzinfo=None) == datetime(2027, 3, day, 9, 0)
    autumn = datetime(2027, 11, 1, 9, 0, tzinfo=NEW_YORK).timestamp()
    due = datetime(2027, 11, 8, 9, 0, tzinfo=NEW_YORK).timestamp()
    assert next_occurrence(autumn, "weekly", due - 1, NEW_YORK) == due
    assert next_occurrence(autumn, "weekly", due, NEW_YORK) == due + 7 * 86400


@pytest.mark.asyncio
async def test_a_long_message_from_chat_is_cut_and_the_confirmation_fits(tmp_path: Path) -> None:
    cog = _cog(path=tmp_path)
    me = SimpleNamespace(id=1, mention="<@1>")
    reply = await cog._set_reminder_logic(SimpleNamespace(id=70), me, "10 minutes", "x" * 5000, "42", creator=me)
    (stored,) = cog.store.pending()
    assert len(stored.message) <= 1000 and len(reply) < 2000
    assert f"<t:{int(stored.due_at)}:F>" in reply


def _deliverable(tmp_path: Path, compose: Any, monkeypatch: pytest.MonkeyPatch) -> tuple:
    cog = _cog(path=tmp_path)
    sent: List[str] = []

    async def send(content: str, **kwargs: Any) -> None:
        sent.append(content)

    channel = SimpleNamespace(id=70, send=send)
    user = SimpleNamespace(id=1, mention="<@1>", display_name="Al", send=send)
    cog.bot.get_channel = lambda channel_id: channel
    cog.bot.get_user = lambda user_id: user
    cog.bot.orchestrator = None
    monkeypatch.setattr("cogs.remind.compose_reminder", compose)
    return cog, sent


def _add(cog: Any, message: str = "water") -> int:
    return cog.store.add(
        guild_id="42", channel_id=70, creator_id=1, target_id=1, message=message, created_at=0, due_at=cog._now() - 1
    )


@pytest.mark.asyncio
async def test_a_reminder_cancelled_while_it_is_written_is_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancel_meanwhile(*args: Any) -> str:
        assert cog.store.cancel(reminder_id, 1)
        return "hello"

    cog, sent = _deliverable(tmp_path, cancel_meanwhile, monkeypatch)
    reminder_id = _add(cog)
    await cog._deliver_due(cog._now())
    assert sent == [] and cog.store.pending() == []


@pytest.mark.asyncio
async def test_an_old_overlong_reminder_is_still_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*args: Any) -> None:
        return None

    cog, sent = _deliverable(tmp_path, nothing, monkeypatch)
    _add(cog, "y" * 3000)
    await cog._deliver_due(cog._now())
    assert len(sent) == 1 and len(sent[0]) <= 2000 and "<@1>" in sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat, first, next_day", [
    ("daily", datetime(2027, 3, 13, 9), datetime(2027, 3, 14, 9)),
    ("weekly", datetime(2027, 10, 31, 9), datetime(2027, 11, 7, 9)),
])
async def test_delivery_reschedules_on_the_guild_wall_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repeat: str, first: datetime, next_day: datetime,
) -> None:
    """A delivered repeating reminder keeps the same local hour across DST."""
    async def compose(*args: Any) -> str:
        return "hello"

    cog, sent = _deliverable(tmp_path, compose, monkeypatch)
    cog.guild_zone = lambda guild_id: NEW_YORK
    due = first.replace(tzinfo=NEW_YORK).timestamp()
    cog._now = lambda: due
    reminder_id = cog.store.add(
        guild_id="42", channel_id=70, creator_id=1, target_id=1, message="water",
        created_at=due - 1, due_at=due, repeat=repeat,
    )
    await cog._deliver_due(due)
    (pending,) = cog.store.pending()
    assert sent == ["hello"] and pending.id == reminder_id
    assert pending.due_at == next_day.replace(tzinfo=NEW_YORK).timestamp()


@pytest.mark.asyncio
async def test_due_reminders_do_not_wait_for_each_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    both = asyncio.Barrier(2)

    async def wait_for_the_other(*args: Any) -> str:
        await asyncio.wait_for(both.wait(), 5)
        return "hello"

    cog, sent = _deliverable(tmp_path, wait_for_the_other, monkeypatch)
    _add(cog), _add(cog)
    await cog._deliver_due(cog._now())
    assert sent == ["hello", "hello"]


@pytest.mark.asyncio
async def test_the_list_tool_shows_the_servers_time(tmp_path: Path) -> None:
    from llm.tools.reminder import ReminderTools

    cog = _cog("Asia/Tokyo", path=tmp_path)
    due = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    cog.store.add(guild_id="42", channel_id=70, creator_id=1, target_id=1, message="m", created_at=0, due_at=due.timestamp())
    leaderboard = SimpleNamespace(store=SimpleNamespace(read_optouts=lambda guild_id: set()))
    cogs = {"ReminderCog": cog, "LeaderboardCog": leaderboard}
    runtime = SimpleNamespace(
        bot=SimpleNamespace(get_cog=cogs.get), logger=None,
        message=SimpleNamespace(author=SimpleNamespace(id=1), guild=SimpleNamespace(id=42)),
    )
    listing = next(t for t in ReminderTools(runtime).get_tools() if t.name == "list_reminders")
    assert "2026-12-24 09:00" in await listing.ainvoke({})
