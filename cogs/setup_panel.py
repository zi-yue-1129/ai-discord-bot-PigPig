"""``/setup``: one panel to turn the server's community features on and set them up.

It edits the same settings as the ``/community`` commands (``data/community.db``), for server
managers only, and shows the current state after every change.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from addons.logging import get_logger
from addons.tokens import tokens
from function import func

from .community import CommunityCog
from .community_lib.dates import parse_timezone
from .community_lib.store import GuildSettings
from .language_manager import LanguageManager

PANEL_SECONDS = 600
FEATURES = ["general", "welcome", "birthday", "anniversary", "achievements", "weekly", "playing", "events", "quotes"]
# The setting each feature's on/off button changes.
_SWITCHES = {
    "welcome": "welcome_enabled",
    "birthday": "birthday_enabled",
    "anniversary": "anniversary_enabled",
    "weekly": "weekly_enabled",
    "playing": "playing_enabled",
    "events": "event_sync_enabled",
    "quotes": "quotes_enabled",
}
# The setting each feature's channel menu changes.
_CHANNELS = {
    "general": "announce_channel_id",
    "welcome": "welcome_channel_id",
    "weekly": "weekly_channel_id",
    "playing": "playing_channel_id",
    "quotes": "quotes_channel_id",
}


class TextSettingModal(discord.ui.Modal):
    """A one-field form for a setting that is typed (time zone, welcome note)."""

    value = discord.ui.TextInput(required=False)

    def __init__(self, view: "SetupView", setting: str, title: str, current: str, max_length: int) -> None:
        super().__init__(title=title[:45])
        self.panel = view
        self.setting = setting
        self.value.label = title[:45]
        self.value.default = current
        self.value.max_length = max_length

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.panel.interaction_check(interaction):
            return
        text = str(self.value.value or "").strip()
        if self.setting == "timezone":
            if text and parse_timezone(text) is None:
                await interaction.response.send_message(self.panel.t("invalid_timezone"), ephemeral=True)
                return
            await self.panel.change(interaction, timezone=text or None)
        else:
            await self.panel.change(interaction, welcome_note=text)


class SetupView(discord.ui.View):
    """The panel: a feature menu, then that feature's switch, channel and options."""

    def __init__(self, cog: "SetupCog", guild: Any, user_id: int) -> None:
        super().__init__(timeout=PANEL_SECONDS)
        self.cog = cog
        self.guild = guild
        self.user_id = user_id
        self.feature = "general"
        self.notice = ""
        self.origin: Any = None
        self.build()

    def t(self, key: str, **kwargs: Any) -> str:
        return self.cog.t(self.guild.id, key, **kwargs)

    @property
    def settings(self) -> GuildSettings:
        return self.cog.community.store.get_settings(self.guild.id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the person who opened the panel, and only while they still manage the server."""
        permissions = getattr(interaction.user, "guild_permissions", None)
        manages = bool(permissions and permissions.manage_guild) or interaction.user.id == getattr(tokens, "bot_owner_id", 0)
        if interaction.user.id != self.user_id or not manages:
            await interaction.response.send_message(self.t("no_permission"), ephemeral=True)
            return False
        return True

    def embed(self) -> discord.Embed:
        text = self.cog.community._status_text(self.guild, self.settings)
        embed = discord.Embed(title=self.t("title"), description=text[:4096], colour=discord.Colour.blurple())
        help_text = self.t(f"help_{self.feature}")
        if self.notice:
            help_text += f"\n⚠️ {self.notice}"
        embed.add_field(name=self.t(f"feature_{self.feature}"), value=help_text[:1024], inline=False)
        return embed

    # ------------------------------------------------------------ components
    def build(self) -> None:
        """Puts the components of the chosen feature on the panel."""
        self.clear_items()
        settings = self.settings
        menu = discord.ui.Select(
            row=0,
            options=[
                discord.SelectOption(label=self.t(f"feature_{name}"), value=name, default=name == self.feature)
                for name in FEATURES
            ],
        )
        menu.callback = self._choose_feature(menu)
        self.add_item(menu)

        switch = _SWITCHES.get(self.feature)
        if switch:
            on = getattr(settings, switch)
            self._button(
                self.t("turn_off" if on else "turn_on"),
                discord.ButtonStyle.danger if on else discord.ButtonStyle.success,
                lambda interaction: self.change(interaction, **{switch: not on}),
            )
        if self.feature == "welcome":
            farewell = settings.farewell_enabled
            self._button(
                self.t("farewell_off" if farewell else "farewell_on"), discord.ButtonStyle.secondary,
                lambda interaction: self.change(interaction, farewell_enabled=not farewell),
            )
            self._button(
                self.t("edit_note"), discord.ButtonStyle.secondary,
                lambda interaction: interaction.response.send_modal(
                    TextSettingModal(self, "welcome_note", self.t("note_label"), self.settings.welcome_note, 300)
                ),
            )
        if self.feature == "general":
            self._button(
                self.t("edit_timezone"), discord.ButtonStyle.secondary,
                lambda interaction: interaction.response.send_modal(
                    TextSettingModal(self, "timezone", self.t("timezone_label"), self.settings.timezone or "", 64)
                ),
            )

        column = _CHANNELS.get(self.feature)
        if column:
            channels = discord.ui.ChannelSelect(
                row=2, placeholder=self.t("pick_channel"), min_values=0, max_values=1,
                channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            )
            channels.callback = self._choose_channel(column, channels)
            self.add_item(channels)

        if self.feature == "birthday":
            self._menu(3, "birthday_hour", range(24), settings.birthday_hour, lambda h: self.t("hour_option", hour=h))
            roles = discord.ui.RoleSelect(row=4, placeholder=self.t("pick_role"), min_values=0, max_values=1)
            roles.callback = self._choose_role(roles)
            self.add_item(roles)
        elif self.feature == "achievements":
            self._menu(
                3, "achievement_mode", ["off", "reply", "channel"], settings.achievement_mode,
                lambda mode: self.t(f"mode_{mode}"),
            )
        elif self.feature == "weekly":
            self._menu(3, "weekly_day", range(7), settings.weekly_day, lambda day: self.t(f"day_{day}"))
            self._menu(4, "weekly_hour", range(24), settings.weekly_hour, lambda h: self.t("hour_option", hour=h))
        elif self.feature == "playing":
            self._menu(
                3, "playing_min_players", range(2, 11), settings.playing_min_players,
                lambda count: self.t("players_option", count=count),
            )
        elif self.feature == "quotes":
            self._menu(
                3, "quotes_threshold", range(2, 11), settings.quotes_threshold,
                lambda count: self.t("stars_option", count=count),
            )

    def _button(self, label: str, style: discord.ButtonStyle, press: Callable[[discord.Interaction], Any]) -> None:
        button = discord.ui.Button(label=label[:80], style=style, row=1)

        async def callback(interaction: discord.Interaction) -> None:
            await press(interaction)

        button.callback = callback
        self.add_item(button)

    def _menu(self, row: int, column: str, values: Any, current: Any, label: Callable[[Any], str]) -> None:
        options = {str(value): value for value in values}
        menu = discord.ui.Select(
            row=row,
            options=[
                discord.SelectOption(label=label(value)[:100], value=key, default=value == current)
                for key, value in options.items()
            ],
        )

        async def callback(interaction: discord.Interaction) -> None:
            await self.change(interaction, **{column: options[menu.values[0]]})

        menu.callback = callback
        self.add_item(menu)

    # ------------------------------------------------------------ changes
    def _choose_feature(self, menu: discord.ui.Select) -> Callable:
        async def callback(interaction: discord.Interaction) -> None:
            self.feature = menu.values[0]
            self.notice = ""
            await self.show(interaction)

        return callback

    def _choose_channel(self, column: str, menu: discord.ui.ChannelSelect) -> Callable:
        async def callback(interaction: discord.Interaction) -> None:
            await self.change(interaction, **{column: menu.values[0].id if menu.values else None})

        return callback

    def _choose_role(self, menu: discord.ui.RoleSelect) -> Callable:
        async def callback(interaction: discord.Interaction) -> None:
            if not menu.values:
                await self.change(interaction, birthday_role_id=None)
                return
            role = menu.values[0]
            # The same rules as /community birthdays: the bot hands the role out by itself.
            problem = CommunityCog._birthday_role_problem(interaction, role)
            if problem:
                await interaction.response.send_message(
                    self.cog.community._t(self.guild.id, problem, role=role.mention),
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            await self.change(interaction, birthday_role_id=role.id)

        return callback

    def _warning(self, settings: GuildSettings) -> str:
        """What would keep the chosen feature from working, if anything."""
        me = getattr(self.guild, "me", None)
        if me is None:
            return ""
        if self.feature == "events":
            permissions = me.guild_permissions
            if settings.event_sync_enabled and not (
                getattr(permissions, "create_events", False) or permissions.manage_events
            ):
                return self.t("need_events_permission")
            return ""
        column = _CHANNELS.get(self.feature)
        channel_id = getattr(settings, column) if column else None
        channel = self.guild.get_channel(channel_id) if channel_id else None
        if channel is not None:
            permissions = channel.permissions_for(me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                return self.t("cannot_send", channel=channel.mention)
        return ""

    async def change(self, interaction: discord.Interaction, **changes: Any) -> None:
        settings = self.cog.community.store.update_settings(self.guild.id, **changes)
        self.notice = self._warning(settings)
        await self.show(interaction)

    async def show(self, interaction: discord.Interaction) -> None:
        self.build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self) -> None:
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(view=None)
        except discord.HTTPException:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        await func.report_error(error, "setup panel")


class SetupCog(commands.Cog):
    """A panel for server managers to set up the community features."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.lang_manager: Optional[LanguageManager] = None
        self.logger = get_logger(server_id="Bot", source="setup_panel")

    async def cog_load(self) -> None:
        self.lang_manager = LanguageManager.get_instance(self.bot)

    @property
    def community(self) -> Any:
        return self.bot.get_cog("CommunityCog")

    def t(self, guild_id: Any, key: str, **kwargs: Any) -> str:
        if self.lang_manager is None:
            return key
        return self.lang_manager.translate(str(guild_id), "commands", "setup", "responses", key, **kwargs)

    @app_commands.command(name="setup", description="Set up this server's community features in one panel")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def setup_command(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        if self.community is None:
            await interaction.response.send_message(self.t(guild_id, "unavailable"), ephemeral=True)
            return
        view = SetupView(self, interaction.guild, interaction.user.id)
        # The command is also checked here: server admins can give it to other roles.
        if not await view.interaction_check(interaction):
            return
        view.origin = interaction
        await interaction.response.send_message(
            embed=view.embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SetupCog(bot))
