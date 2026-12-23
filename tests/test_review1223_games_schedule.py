"""Schedules: hostile or large files, who may read them, and event notices (review 2026-12-23)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

GUILD_ID = 42


class _Language:
    def translate(self, guild_id: str, *keys: str, **kwargs: Any) -> str:
        return " ".join([keys[-1], *(str(value) for value in kwargs.values())])


@pytest.fixture
def cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from cogs.schedule import ScheduleManager

    monkeypatch.chdir(tmp_path)
    cog = ScheduleManager(SimpleNamespace(get_channel=lambda channel_id: None, get_user=lambda user_id: None))
    cog.lang_manager = _Language()
    return cog


def _bomb(levels: int) -> bytes:
    lines = ["a0: &a0 [xxxxxxxxxx, xxxxxxxxxx]"]
    lines += [f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, levels)]
    return ("\n".join(lines) + f"\nmonday:\n  - time: '09:00-10:00'\n    description: *a{levels - 1}\n").encode()


@pytest.mark.asyncio
async def test_nested_aliases_never_grow(cog: Any) -> None:
    await cog._core_upload_schedule(1, 5, _bomb(12))
    data = cog._load_user_schedule(1)
    assert len(str(data)) < 2000 and data["schedule"]["monday"] == [{"time": "09:00-10:00"}]
    assert len(cog.format_full_schedule(data["schedule"])) < 2000


@pytest.mark.asyncio
async def test_a_file_stored_before_the_fix_is_cleaned_when_read(cog: Any) -> None:
    body = _bomb(12).decode().replace("\n", "\n  ")
    Path(cog.schedule_dir, "1.yaml").write_text(f"channel_id: 5\nschedule:\n  {body}", encoding="utf-8")
    assert len(str(cog._load_user_schedule(1))) < 2000


@pytest.mark.asyncio
async def test_merge_keys_and_big_files_are_refused(cog: Any) -> None:
    from cogs.schedule import MAX_UPLOAD_BYTES, ScheduleTooLargeError

    with pytest.raises(Exception, match="yaml_parse_error"):
        await cog._core_upload_schedule(1, 5, b"a: &a {k: v}\nmonday: {<<: [*a, *a]}\n")
    with pytest.raises(ScheduleTooLargeError):
        await cog._core_upload_schedule(1, 5, b"#" * (MAX_UPLOAD_BYTES + 1))
    assert cog._load_user_schedule(1) is None


@pytest.mark.asyncio
async def test_shared_days_and_plain_schedules_still_work(cog: Any) -> None:
    await cog._core_upload_schedule(
        1, 5, "Monday: &m\n  - time: 09:00-10:00\n    description: 數學\n  - time: 10:00-11:00\n    description: ''\nFriday: *m\nSunday:\n".encode()
    )
    events = [{"time": "09:00-10:00", "description": "數學"}, {"time": "10:00-11:00", "description": ""}]
    assert cog._load_user_schedule(1)["schedule"] == {"Monday": events, "Friday": events, "Sunday": []}


@pytest.mark.asyncio
async def test_uploading_again_keeps_the_notices_on(cog: Any) -> None:
    await cog._core_upload_schedule(1, 5, b"monday: []\n")
    data = cog._load_user_schedule(1)
    data["notify"] = {"enabled": True, "minutes_before": 5}
    cog._save_user_schedule(1, data)
    await cog._core_upload_schedule(1, 5, b"tuesday: []\n")
    data = cog._load_user_schedule(1)
    assert data["notify"] == {"enabled": True, "minutes_before": 5} and data["schedule"] == {"tuesday": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader, allowed", [(2, False), (3, True)])
async def test_a_schedule_is_shown_only_to_who_can_read_its_channel(cog: Any, reader: int, allowed: bool) -> None:
    await cog._core_upload_schedule(1, 6, "monday:\n  - {time: 09:00-10:00, description: 秘密}\n".encode())
    private_readers = {1, 3}  # the owner and one friend
    channels = {
        5: SimpleNamespace(permissions_for=lambda member: SimpleNamespace(read_messages=True)),
        6: SimpleNamespace(permissions_for=lambda member: SimpleNamespace(read_messages=member.id in private_readers)),
    }

    async def fetch_member(user_id: int) -> Any:
        return SimpleNamespace(id=user_id)

    guild = SimpleNamespace(id=GUILD_ID, fetch_member=fetch_member, get_channel=channels.get)
    interaction = SimpleNamespace(guild_id=GUILD_ID, guild=guild, user=SimpleNamespace(id=reader), channel_id=5)
    answer = await cog._core_query_schedule(interaction, "full", 1)
    assert ("秘密" in answer) is allowed
    assert allowed or answer == "permission_denied"


@pytest.mark.asyncio
async def test_two_events_at_the_same_time_are_both_announced_once(cog: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import cogs.schedule as schedule_module

    class Monday(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 10, 26, 8, 50, tzinfo=tz)

    monkeypatch.setattr(schedule_module, "datetime", Monday)
    await cog._core_upload_schedule(1, 5, (
        b"monday:\n  - {time: '09:00-10:00', description: Math}\n  - {time: '09:00-11:00', description: Lab}\n"
    ))
    data = cog._load_user_schedule(1)
    data["notify"] = {"enabled": True, "minutes_before": 10}
    cog._save_user_schedule(1, data)
    sent: List[str] = []

    async def record(user_id: int, channel_id: int, time_range: str, description: str, lead: int) -> None:
        sent.append(description)

    cog._send_event_notice = record
    reads: List[str] = []
    read = schedule_module.read_schedule_file
    monkeypatch.setattr(schedule_module, "read_schedule_file", lambda path: reads.append(path) or read(path))
    await cog.notify_upcoming.coro(cog)
    await cog.notify_upcoming.coro(cog)
    assert sent == ["Math", "Lab"]
    assert len(reads) == 1  # an unchanged file is not parsed every minute
