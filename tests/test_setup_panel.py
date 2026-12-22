"""The ``/setup`` panel: who may use it, what each feature shows, and what a change saves."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import discord
import pytest

from cogs.community import CommunityCog
from cogs.community_lib.store import CommunityStore
from cogs.setup_panel import FEATURES, SetupCog, SetupView


class Response:
    def __init__(self) -> None:
        self.messages: List[str] = []
        self.edits = 0

    async def send_message(self, content: Any = None, **_: Any) -> None:
        self.messages.append(content)

    async def edit_message(self, **_: Any) -> None:
        self.edits += 1


def interaction(user_id: int = 5, manage: bool = True) -> Any:
    permissions = SimpleNamespace(manage_guild=manage)
    return SimpleNamespace(user=SimpleNamespace(id=user_id, guild_permissions=permissions), response=Response())


@pytest.fixture
def panel(tmp_path: Any) -> SetupView:
    bot = SimpleNamespace()
    community = CommunityCog(bot, CommunityStore(tmp_path / "community.db"))
    bot.get_cog = {"CommunityCog": community}.get
    guild = SimpleNamespace(id=1, me=None, get_channel=lambda _: None)
    return SetupView(SetupCog(bot), guild, 5)


@pytest.mark.asyncio
async def test_every_feature_builds_within_discords_rows(panel: SetupView) -> None:
    for feature in FEATURES:
        panel.feature = feature
        panel.build()
        panel.to_components()  # raises when a row is overfull
        assert panel.embed().fields[0].name


@pytest.mark.asyncio
async def test_only_the_opener_with_manage_server_may_use_it(panel: SetupView) -> None:
    assert await panel.interaction_check(interaction())
    assert not await panel.interaction_check(interaction(user_id=6))
    assert not await panel.interaction_check(interaction(manage=False))


@pytest.mark.asyncio
async def test_the_switch_saves_the_setting(panel: SetupView) -> None:
    panel.feature = "quotes"
    panel.build()
    button = next(item for item in panel.children if isinstance(item, discord.ui.Button))
    press = interaction()
    await button.callback(press)
    assert panel.settings.quotes_enabled and press.response.edits == 1
