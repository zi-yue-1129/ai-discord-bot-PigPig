"""Chinese and Japanese times, and reading them on the server's clock."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cogs.remind_lib.timewords import parse_time_words

# A Tuesday afternoon.
NOW = datetime(2026, 12, 22, 17, 30)


@pytest.mark.parametrize("text, length", [
    ("半小時後", timedelta(minutes=30)),
    ("一個半小時後", timedelta(minutes=90)),
    ("兩小時後", timedelta(hours=2)),
    ("1小時30分鐘後", timedelta(minutes=90)),
    ("十分鐘後", timedelta(minutes=10)),
    ("10分鐘", timedelta(minutes=10)),
    ("再過10分鐘", timedelta(minutes=10)),
    ("１０分後", timedelta(minutes=10)),
    ("3天後", timedelta(days=3)),
    ("兩週後", timedelta(weeks=2)),
    ("1時間後", timedelta(hours=1)),
    ("兩個月後", datetime(2027, 2, 22, 17, 30) - NOW),
])
def test_lengths_of_time(text: str, length: timedelta) -> None:
    assert parse_time_words(text, NOW) == length


@pytest.mark.parametrize("text, moment", [
    ("明天早上8點", datetime(2026, 12, 23, 8, 0)),
    ("明天晚上8点", datetime(2026, 12, 23, 20, 0)),
    ("晚上8點", datetime(2026, 12, 22, 20, 0)),
    ("8點", datetime(2026, 12, 22, 20, 0)),
    ("下午3點半", datetime(2026, 12, 23, 15, 30)),
    ("凌晨2點", datetime(2026, 12, 23, 2, 0)),
    ("今晚12點", datetime(2026, 12, 23, 0, 0)),
    ("中午12點", datetime(2026, 12, 23, 12, 0)),
    ("今天早上8點", datetime(2026, 12, 22, 8, 0)),  # past: the caller says so
    ("星期五晚上8點", datetime(2026, 12, 25, 20, 0)),
    ("週二下午3點", datetime(2026, 12, 29, 15, 0)),
    ("下週一早上9點", datetime(2026, 12, 28, 9, 0)),
    ("大後天晚上七點一刻", datetime(2026, 12, 25, 19, 15)),
    ("明天 20:00", datetime(2026, 12, 23, 20, 0)),
    ("明天早上", datetime(2026, 12, 23, 9, 0)),
    ("12月31日晚上11點半", datetime(2026, 12, 31, 23, 30)),
    ("1月5號早上10點", datetime(2027, 1, 5, 10, 0)),
    ("下個月5號中午", datetime(2027, 1, 5, 12, 0)),
    ("明日の午後8時", datetime(2026, 12, 23, 20, 0)),
    ("来週の月曜日の朝9時", datetime(2026, 12, 28, 9, 0)),
])
def test_days_and_clock_times(text: str, moment: datetime) -> None:
    assert parse_time_words(text, NOW) == moment


@pytest.mark.parametrize("text", ["", "隨便", "開會", "明天開會", "晚上8點吃藥", "3日間", "8分", "99點", "in 2 hours", "8pm"])
def test_other_text_is_left_to_the_general_parser(text: str) -> None:
    assert parse_time_words(text, NOW) is None


def _cog(zone: str) -> Any:
    # Imported here: a module-level import would leave other test files patching a different module object.
    from cogs.remind import ReminderCog

    community = SimpleNamespace(
        store=SimpleNamespace(read_settings=lambda guild_id: SimpleNamespace(timezone=zone)),
    )
    cog = ReminderCog(SimpleNamespace(get_cog=lambda name: community if name == "CommunityCog" else None))
    cog._now = lambda: datetime(2026, 12, 22, 9, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    return cog


@pytest.mark.parametrize("text", ["明天早上8點", "tomorrow 8am", "2026-12-23 08:00:00"])
def test_clock_times_are_read_in_the_servers_zone(text: str) -> None:
    assert _cog("Asia/Taipei").parse_time(text, "42") == datetime(2026, 12, 23, 8, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def test_lengths_and_written_offsets_ignore_the_zone() -> None:
    cog = _cog("Asia/Taipei")
    assert cog.parse_time("半小時後", "42").timestamp() == cog._now() + 1800
    assert cog.parse_time("in 30 minutes", "42").timestamp() == cog._now() + 1800
    written = cog.parse_time("2026-12-23 08:00:00 +00:00", "42")
    assert written == datetime(2026, 12, 23, 8, 0, tzinfo=ZoneInfo("UTC"))


def test_next_weekday_is_understood() -> None:
    assert _cog("Asia/Taipei").parse_time("next monday at 9am", "42").replace(tzinfo=None) == datetime(2026, 12, 28, 9, 0)


@pytest.mark.parametrize("default,expected", [("", "Asia/Taipei"), ("America/New_York", "America/New_York")])
def test_without_a_guild_timezone_reminders_use_the_default(
    monkeypatch: pytest.MonkeyPatch, default: str, expected: str
) -> None:
    """An empty guild setting uses an explicit owner default or Asia/Taipei."""
    cog = _cog("")
    monkeypatch.setitem(cog.guild_zone.__func__.__globals__, "base_config", SimpleNamespace(community={"default_timezone": default}))
    assert cog.parse_time("2026-12-23 08:00:00", 42) == datetime(2026, 12, 23, 8, tzinfo=ZoneInfo(expected))


def test_community_default_is_taipei_even_on_a_non_taipei_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Community dates ignore the machine timezone when the owner sets none."""
    import time
    from cogs.community_lib.dates import local_now

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        instant = datetime(2026, 12, 22, 18, tzinfo=ZoneInfo("UTC"))
        assert local_now(instant, None).hour == 2
        assert local_now(instant, None, "America/New_York").hour == 13
        assert local_now(instant, "UTC", "America/New_York").hour == 18
    finally:
        monkeypatch.undo()
        time.tzset()
