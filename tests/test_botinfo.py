"""/botinfo counts every slash command, also those of a GroupCog."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.botinfo import BotInfo


class Grouped(commands.GroupCog, group_name="grouped"):
    @app_commands.command(name="one", description="One")
    async def one(self, interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="two", description="Two")
    async def two(self, interaction: discord.Interaction) -> None: ...


class Plain(commands.Cog):
    group = app_commands.Group(name="group", description="A group")

    @group.command(name="inner", description="Inner")
    async def inner(self, interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="solo", description="Solo")
    async def solo(self, interaction: discord.Interaction) -> None: ...

    @commands.command()
    async def prefixed(self, ctx: Any) -> None: ...


@pytest.mark.asyncio
async def test_group_subcommands_are_counted() -> None:
    bot = SimpleNamespace(
        cogs={"Grouped": Grouped(), "Plain": Plain()}, latency=0.1, user=None, guilds=[], get_all_channels=lambda: []
    )
    interaction = SimpleNamespace(
        client=bot, guild_id=1, response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock()
    )
    cog = BotInfo(bot)

    await cog.botinfo.callback(cog, interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    modules = embed.fields[2].value
    assert "Grouped: 2 commands" in modules and "Plain: 3 commands" in modules
