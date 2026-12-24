"""Reads the everyday Chinese and Japanese ways of saying when, which dateparser does not.

``parse_time_words`` only answers when the whole text is a time it understands, so anything
else is left to the general parser.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import List, Optional, Union

_NUMBER = r"(?:\d+|[零一二兩两三四五六七八九十]+)"
# Lengths of time may also be written with a decimal point ("1.5小時後").
_AMOUNT = rf"(?:\d+\.\d+|{_NUMBER})"
_DIGITS = {"零": 0, "一": 1, "二": 2, "兩": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# Unit words of a length of time, longest first so that 分鐘 is not read as 分.
_UNITS = {
    "seconds": ("秒鐘", "秒钟", "秒"),
    "minutes": ("分鐘", "分钟", "分間", "分"),
    "hours": ("個小時", "个小时", "小時", "小时", "個鐘頭", "个钟头", "鐘頭", "钟头", "時間", "時", "鐘", "钟"),
    "days": ("天", "日間", "日"),
    "weeks": ("週間", "個星期", "个星期", "星期", "個禮拜", "个礼拜", "禮拜", "礼拜", "週", "周"),
    "months": ("個月", "个月", "ヶ月", "か月", "カ月"),
    "years": ("年間", "年"),
}
_UNIT_NAMES = {word: name for name, words in _UNITS.items() for word in words}
# Words that read as a length of time even without 後: "10分鐘" is one, "10日" or "3時" is a date or a clock time.
_UNITS_ALONE = {"秒鐘", "秒钟", "分鐘", "分钟", "分間", "個小時", "个小时", "小時", "小时", "個鐘頭", "个钟头", "鐘頭", "钟头", "時間"}
_UNIT = "|".join(sorted(_UNIT_NAMES, key=len, reverse=True))
_PART = re.compile(rf"(?:(?P<half_first>半)(?:個|个)?|(?P<number>{_AMOUNT})(?:個|个)?(?P<half_mid>半)?)(?P<unit>{_UNIT})(?P<half_last>半)?")
_AFTER = ("之後", "之后", "以後", "以后", "後", "后", "あと")

_DAY_WORDS = {
    "大後天": (3, None), "大后天": (3, None), "明後日": (2, None), "後天": (2, None), "后天": (2, None),
    "あさって": (2, None), "明天": (1, None), "明日": (1, None), "あした": (1, None), "今天": (0, None),
    "今日": (0, None), "きょう": (0, None), "明晚": (1, "evening"), "明早": (1, "morning"),
    "今晚": (0, "evening"), "今夜": (0, "evening"), "今晩": (0, "evening"), "今早": (0, "morning"),
    "今朝": (0, "morning"),
}
_PERIODS = {
    "凌晨": "dawn", "半夜": "dawn", "深夜": "night", "早上": "morning", "早晨": "morning", "清晨": "morning",
    "上午": "morning", "午前": "morning", "朝": "morning", "中午": "noon", "正午": "noon", "下午": "afternoon",
    "午後": "afternoon", "午后": "afternoon", "傍晚": "evening", "晚上": "evening", "晚間": "evening",
    "晚间": "evening", "夜晚": "evening", "夜裡": "evening", "夜里": "evening", "夜": "evening", "晚": "evening",
}
# The hour meant when a part of day comes with no clock time.
_PERIOD_HOURS = {"dawn": 1, "morning": 9, "noon": 12, "afternoon": 15, "evening": 20, "night": 23}
_WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}
_JA_WEEKDAYS = "月火水木金土日"

_DATE = re.compile(
    rf"(?:(?P<year>\d{{4}})年)?(?:(?P<month>{_NUMBER})月|(?P<next_month>下個月|下个月|来月))(?P<day>{_NUMBER})(?:日|號|号)"
    rf"|(?P<this_month>這個月|这个月|本月|今月)?の?(?P<day3>{_NUMBER})(?:日|號|号)"
    r"|(?:(?P<year2>\d{4})[/-])?(?P<month2>\d{1,2})[/-](?P<day2>\d{1,2})(?!\d)"
)
_WEEKDAY = re.compile(
    r"(?P<week>下下|下|這|这|本|今週の|来週の|来週|今週)?(?:個|个)?"
    r"(?:(?:星期|禮拜|礼拜|週|周)(?P<zh>[一二三四五六日天1-7])|(?P<ja>[月火水木金土日])曜日?)"
)
_CLOCK = re.compile(
    rf"(?P<hour>{_NUMBER})(?:(?:點|点|時)(?:鐘|钟)?(?:(?P<half>半)|(?P<quarter>[一三])刻|(?P<minute>{_NUMBER})分?)?"
    r"|:(?P<minute2>\d{2})(?::(?P<second>\d{2}))?)"
)
_FILLERS = re.compile(r"[\s,、。的の]+|に$")


def _number(text: str) -> Optional[int]:
    """The value of "15" or of a Chinese number below 100; None when it is neither."""
    if text.isdigit():
        return int(text)
    if "十" not in text:
        return _DIGITS.get(text) if len(text) == 1 else None
    tens, _, ones = text.partition("十")
    if (tens and tens not in _DIGITS) or (ones and ones not in _DIGITS):
        return None
    return (_DIGITS[tens] if tens else 1) * 10 + (_DIGITS[ones] if ones else 0)


def add_months(moment: datetime, months: int) -> datetime:
    """``moment`` moved by ``months`` calendar months, on the month's last day when it is shorter."""
    index = moment.year * 12 + moment.month - 1 + months
    year, month = divmod(index, 12)
    return moment.replace(year=year, month=month + 1, day=min(moment.day, calendar.monthrange(year, month + 1)[1]))


def _length(text: str, now: datetime) -> Optional[timedelta]:
    """A length of time from now: "半小時後", "一個半小時後", "1小時30分鐘後", "3日後"."""
    after = next((word for word in _AFTER if text.endswith(word)), None)
    body = text[: -len(after)] if after else text
    before = next((word for word in ("再過", "再过", "過", "过") if body.startswith(word)), None)
    if before:
        body = body[len(before):]
    later = bool(after or before)
    seconds, months, position = 0.0, 0, 0
    unit = ""
    sizes = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400, "weeks": 604800}
    while position < len(body):
        match = _PART.match(body, position)
        if match is None:
            # "1小時30" leaves out the last 分.
            minutes = body[position:]
            if unit == "hours" and re.fullmatch(r"\d{1,2}", minutes):
                seconds += int(minutes) * 60
                break
            return None
        word = match["unit"]
        # Once one unit says it is a length, the rest are too: "1小時30分".
        if not later and word not in _UNITS_ALONE:
            return None
        later = True
        unit = _UNIT_NAMES[word]
        half = 0.5 if (match["half_first"] or match["half_mid"] or match["half_last"]) else 0.0
        if match["half_first"]:
            count = 0
        else:
            count = float(match["number"]) if "." in match["number"] else _number(match["number"])
        if count is None or count > 100000:
            return None
        if unit in ("months", "years"):
            per = 12 if unit == "years" else 1
            if not float((count + half) * per).is_integer():
                return None
            months += int((count + half) * per)
        else:
            seconds += (count + half) * sizes[unit]
        position = match.end()
        if body.startswith("又", position) or body.startswith("零", position):
            position += 1
    if not body or (not seconds and not months):
        return None
    try:
        return (add_months(now, months) - now) + timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        return None


class _Text:
    """The text still to be read; each ``take`` removes what it matched."""

    def __init__(self, text: str) -> None:
        self.rest = text

    def take(self, pattern: re.Pattern) -> Optional[re.Match]:
        match = pattern.search(self.rest)
        if match:
            self.rest = self.rest[: match.start()] + " " + self.rest[match.end():]
        return match

    def take_word(self, words: List[str]) -> Optional[str]:
        for word in sorted(words, key=len, reverse=True):
            if word in self.rest:
                self.rest = self.rest.replace(word, " ", 1)
                return word
        return None


def _calendar_date(match: re.Match, today: date) -> Optional[date]:
    """The date a matched "12月31日", "下個月5號", "25日" or "12/31" names; without a year, the next one."""
    try:
        if match["day3"]:
            day = _number(match["day3"])
            if not day or day > 31:
                return None
            if match["this_month"]:
                return date(today.year, today.month, day)
            # The next month that has this day: at most the one after a shorter month.
            first = datetime(today.year, today.month, 1)
            months = (add_months(first, ahead) for ahead in range(3))
            fitting = (m for m in months if day <= calendar.monthrange(m.year, m.month)[1])
            return next(found for m in fitting if (found := date(m.year, m.month, day)) >= today)
        if match["next_month"]:
            moved = add_months(datetime(today.year, today.month, 1), 1)
            return date(moved.year, moved.month, _number(match["day"]))
        year = match["year"] or match["year2"]
        month = _number(match["month"] or match["month2"])
        day = _number(match["day"] or match["day2"])
        if year:
            return date(int(year), month, day)
        this_year = date(today.year, month, day)
        return this_year if this_year >= today else date(today.year + 1, month, day)
    except (TypeError, ValueError):
        return None


def _clock_time(text: str, now: datetime) -> Optional[datetime]:
    """A day and/or clock time: "明天早上8點", "星期五晚上8點", "下週一 9:30", "12月31日晚上11點半"."""
    reader = _Text(text)
    today = now.date()
    day: Optional[date] = None
    period: Optional[str] = None
    weekly = False

    dated = reader.take(_DATE)
    if dated:
        day = _calendar_date(dated, today)
        if day is None:
            return None
    else:
        weekday = reader.take(_WEEKDAY)
        if weekday:
            index = _WEEKDAYS[weekday["zh"]] if weekday["zh"] else _JA_WEEKDAYS.index(weekday["ja"])
            week = weekday["week"]
            monday = today - timedelta(days=today.weekday())
            if week is None:
                day = today + timedelta(days=(index - today.weekday()) % 7)
                weekly = True
            else:
                weeks = 2 if week == "下下" else 1 if week in ("下", "来週の", "来週") else 0
                day = monday + timedelta(weeks=weeks, days=index)
        else:
            word = reader.take_word(list(_DAY_WORDS))
            if word:
                offset, period = _DAY_WORDS[word]
                day = today + timedelta(days=offset)

    if period is None:
        word = reader.take_word(list(_PERIODS))
        if word:
            period = _PERIODS[word]

    clock = reader.take(_CLOCK)
    if _FILLERS.sub("", reader.rest):
        return None
    if clock is None and day is None and period is None:
        return None

    next_day = 0
    second = 0
    if clock is None:
        # "明天" alone keeps the time of day; "明天早上" and "晚上" get the usual hour.
        hour, minute = (_PERIOD_HOURS[period], 0) if period else (now.hour, now.minute)
        second = 0 if period else now.second
    else:
        hour = _number(clock["hour"])
        if clock["half"]:
            minute = 30
        elif clock["quarter"]:
            minute = 15 if clock["quarter"] == "一" else 45
        else:
            minute = _number(clock["minute"] or clock["minute2"] or "0")
        second = int(clock["second"] or 0)
        if hour is None or minute is None or hour > 24 or minute > 59 or second > 59:
            return None
        if hour == 24:
            hour, next_day = 0, 1
        elif period in ("evening", "night"):
            if hour == 12:
                hour, next_day = 0, 1
            elif hour < 6:
                next_day = 1  # "晚上1點" is after midnight
            elif hour < 12:
                hour += 12
        elif period == "afternoon" and hour < 12:
            hour += 12
        elif period == "noon" and hour < 6:
            hour += 12
        elif period in ("dawn", "morning") and hour == 12:
            hour = 0

    def on(chosen: date, chosen_hour: int) -> datetime:
        moment = datetime(chosen.year, chosen.month, chosen.day, chosen_hour, minute, second)
        return moment + timedelta(days=next_day)

    try:
        if day is None:
            # No day given: the next time the clock shows this. "8點" alone may be 08:00 or 20:00.
            hours = [hour, hour + 12] if period is None and clock is not None and 1 <= hour < 12 else [hour]
            candidates = [on(today + timedelta(days=ahead), h) for ahead in (-1, 0, 1) for h in hours]
            return min((c for c in candidates if c > now), default=None)
        result = on(day, hour)
        if weekly and result <= now:
            result += timedelta(days=7)
        return result
    except (ValueError, OverflowError):
        return None


def parse_time_words(text: str, now: datetime) -> Union[timedelta, datetime, None]:
    """Reads a Chinese or Japanese time.

    Args:
        text: What the user wrote.
        now: The current wall clock time where the reminder is meant (naive).

    Returns:
        A ``timedelta`` for a length of time ("半小時後"), a naive wall clock ``datetime`` for a
        day or clock time ("明天早上8點"), or None when the text is neither.
    """
    text = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not text or len(text) > 60:
        return None
    # Plain ASCII ("8:30", "in 2 hours") is dateparser's job.
    if text.isascii():
        return None
    length = _length(re.sub(r"\s+", "", text), now)
    if length is not None:
        return length
    return _clock_time(text, now)
