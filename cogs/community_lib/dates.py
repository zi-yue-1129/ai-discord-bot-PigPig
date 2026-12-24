"""Date rules for community features: guild local time, birthdays and join anniversaries."""

from __future__ import annotations

import calendar
import sqlite3
from datetime import date, datetime, timezone, tzinfo
from typing import Any, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from addons.logging import get_logger

DEFAULT_TIMEZONE = "Asia/Taipei"
logger = get_logger(server_id="Bot", source=__name__)


def parse_timezone(name: Optional[str]) -> Optional[ZoneInfo]:
    """Returns the time zone called ``name``, or None when it is empty or unknown."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: "Asia" is a folder, not a zone
        return None


def resolve_timezone(
    guild_timezone: Optional[str], default_timezone: Optional[str] = None,
) -> ZoneInfo:
    """Resolve a guild setting, owner default, or the built-in Asia/Taipei zone."""
    return parse_timezone(guild_timezone) or parse_timezone(default_timezone) or ZoneInfo(DEFAULT_TIMEZONE)


def configured_timezone(bot: Any = None, guild_id: Any = None, default_timezone: Optional[str] = None) -> ZoneInfo:
    """Read the current guild time zone and the owner's configured default.

    Args:
        bot: Bot with the community or leaderboard cog, if available.
        guild_id: Guild identifier, or None for the owner's default.
        default_timezone: Explicit owner default; None reads the base configuration.

    Returns:
        The effective time zone, independent of the operating system.
    """
    if default_timezone is None:
        from addons.settings import base_config

        config = getattr(base_config, "community", {}) or {}
        default_timezone = str(config.get("default_timezone") or "")
    name = None
    if guild_id is not None and str(guild_id).isdigit() and hasattr(bot, "get_cog"):
        for cog_name in ("CommunityCog", "LeaderboardCog"):
            store = getattr(bot.get_cog(cog_name), "store", None)
            read_settings = getattr(store, "read_settings", None)
            if not callable(read_settings):
                continue
            try:
                name = read_settings(int(guild_id)).timezone
            except (sqlite3.Error, TypeError, ValueError):
                logger.error("Could not read timezone for guild %s; using the owner default", guild_id, exc_info=True)
            break
    return resolve_timezone(name, default_timezone)


def local_now(now: datetime, guild_timezone: Optional[str], default_timezone: Optional[str] = None) -> datetime:
    """Convert an aware instant to the guild, owner or Asia/Taipei time zone."""
    return now.astimezone(resolve_timezone(guild_timezone, default_timezone))


def celebrated_on(month: int, day: int, year: int) -> Tuple[int, int]:
    """Returns the date a yearly ``month``/``day`` is celebrated in ``year`` (Feb 29 moves to Feb 28)."""
    if month == 2 and day == 29 and not calendar.isleap(year):
        return 2, 28
    return month, day


def is_valid_birthday(month: int, day: int) -> bool:
    """Returns whether ``month``/``day`` exists in some year (Feb 29 counts)."""
    if not 1 <= month <= 12:
        return False
    return 1 <= day <= calendar.monthrange(2024, month)[1]


def birthdays_on(today: date, birthdays: Iterable[Tuple[int, int, int]]) -> List[int]:
    """Returns the user IDs whose birthday is celebrated on ``today``.

    Args:
        today: The guild's local date.
        birthdays: ``(user_id, month, day)`` rows.
    """
    return [user_id for user_id, month, day in birthdays if celebrated_on(month, day, today.year) == (today.month, today.day)]


def anniversary_years(today: date, joined_at: Optional[datetime], local_zone: Optional[tzinfo]) -> int:
    """Returns how many full years a member has been in the guild if ``today`` is their join anniversary, else 0.

    Args:
        today: The guild's local date.
        joined_at: When the member joined (aware, as Discord gives it); None when unknown.
        local_zone: The guild's time zone, to tell which local day they joined on.
    """
    if joined_at is None:
        return 0
    if joined_at.tzinfo is None:
        joined_at = joined_at.replace(tzinfo=timezone.utc)
    joined = joined_at.astimezone(local_zone or resolve_timezone(None))
    years = today.year - joined.year
    if years < 1:
        return 0
    return years if celebrated_on(joined.month, joined.day, today.year) == (today.month, today.day) else 0


def upcoming_birthdays(
    today: date, birthdays: Iterable[Tuple[int, int, int]], within_days: int
) -> List[Tuple[int, date]]:
    """Returns ``(user_id, next date)`` for birthdays in the next ``within_days`` days (today included), soonest first."""
    found: List[Tuple[int, date]] = []
    for user_id, month, day in birthdays:
        for year in (today.year, today.year + 1):
            celebrated = date(year, *celebrated_on(month, day, year))
            if celebrated >= today:
                if (celebrated - today).days < within_days:
                    found.append((user_id, celebrated))
                break
    return sorted(found, key=lambda item: item[1])
