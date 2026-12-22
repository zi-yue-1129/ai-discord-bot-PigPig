import asyncio
import os
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from addons.command_translator import load_tables
from addons.logging import get_logger
from function import func
from .language_manager import LanguageManager

log = get_logger(server_id="Bot", source=__name__)

# /help shows one category at a time: all commands together are over Discord's 6000-character
# limit for one message. A cog that is not listed here shows up under "other".
CATEGORY_COGS: Dict[str, Tuple[str, ...]] = {
    "ai": (
        "UserDataCog", "SummarizerCog", "ImageGenerationCog", "GifTools", "InternetSearchCog",
        "MathCalculatorCog", "SystemPromptCommands", "SystemPromptManagerCog", "EpisodicMemoryService",
    ),
    "music": ("YTMusic", "PlaylistGroup", "MusicGroup", "MusicFilter", "QueueGroup", "MusicSettingsGroup"),
    "community": (
        "CommunityCog", "EventsCog", "ReminderCog", "ScheduleManager", "LeaderboardCog", "StatsCog", "QuotesCog",
    ),
    "games": ("GamesCog", "WheelCog", "StoryManagerCog", "PlayingCog"),
    "admin": ("ChannelManager", "LanguageManager", "UpdateManagerCog", "BotInfo", "HelpCog", "SetupCog"),
    "other": (),
}
_DEFAULT_CATEGORY_NAMES = {
    "talk": "直接聊天", "ai": "AI 與工具", "music": "音樂", "community": "社群與提醒",
    "games": "遊戲與故事", "admin": "設定與管理", "other": "其他",
}
# Discord allows 6000 characters per message and 25 fields per embed; the margin covers the footer.
_EMBED_LIMIT = 5900
_MAX_FIELDS = 25
_MAX_OPTIONS = 25
VIEW_TIMEOUT_SECONDS = 600


class HelpView(discord.ui.View):
    """A dropdown that swaps the help message between its pages."""

    def __init__(self, pages: List[Tuple[str, discord.Embed]], placeholder: str) -> None:
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.pages = pages
        self.message: Any = None
        self.select: discord.ui.Select = discord.ui.Select(
            placeholder=placeholder[:150],
            options=[
                discord.SelectOption(label=label[:100], value=str(index), default=index == 0)
                for index, (label, _) in enumerate(pages)
            ],
        )
        self.select.callback = self._show_page
        self.add_item(self.select)

    async def _show_page(self, interaction: discord.Interaction) -> None:
        index = int(self.select.values[0])
        for position, option in enumerate(self.select.options):
            option.default = position == index
        await interaction.response.edit_message(embed=self.pages[index][1], view=self)

    async def on_timeout(self) -> None:
        """Removes the dropdown once it can no longer answer."""
        if self.message is None:
            return
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            log.debug("Could not remove the help dropdown", exc_info=True)


class HelpCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.lang_manager: Optional[LanguageManager] = None
        # The same tables Discord's own command localisation uses, keyed by the English text.
        self.slash_tables = load_tables(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "translations"))

    async def cog_load(self):
        """當 Cog 載入時初始化語言管理器"""
        self.lang_manager = LanguageManager.get_instance(self.bot)

    def _translate(self, guild_id: str, *keys: str, default: str) -> str:
        """Helper to translate with a safe fallback when keys are missing."""
        if self.lang_manager:
            translated = self.lang_manager.translate(guild_id, *keys, _report_missing=False)
            if translated and not translated.startswith("[Translation not found"):
                return translated
        return default

    def _chunk_field_values(self, lines: List[str], limit: int = 1024) -> List[str]:
        """Split command lines into chunks that respect Discord's 1024-char field limit."""
        chunks: List[str] = []
        current: List[str] = []
        length = 0

        for line in lines:
            line = line[:limit]
            addition = len(line) + (1 if current else 0)
            if current and addition + length > limit:
                chunks.append("\n".join(current))
                current = [line]
                length = len(line)
            else:
                current.append(line)
                length += addition

        if current:
            chunks.append("\n".join(current))

        return chunks

    def _create_embed_page(self, title: str, description: Optional[str]) -> discord.Embed:
        """Create a new embed page for the help command."""
        return discord.Embed(
            title=title,
            description=description,
            color=discord.Color.blue()
        )

    def _build_talk_embed(self, guild_id: str) -> discord.Embed:
        """The page on what the bot does when you just talk to it (its AI tools have no slash command)."""
        embed = self._create_embed_page(
            self._translate(guild_id, "commands", "help", "talk_title", default="💬 Just talk to me"),
            self._translate(
                guild_id, "commands", "help", "talk_description",
                default="Mention me or reply to me, and ask in your own words. For example:",
            ),
        )
        embed.add_field(
            name="\u200b",
            value=self._translate(guild_id, "commands", "help", "talk_examples", default="")[:1024] or "\u200b",
            inline=False,
        )
        return embed

    def _describe(self, guild_id: str, command: Any, table: Dict[str, str]) -> str:
        """A command's description in the server's language, falling back to its own text."""
        own = command.description or self._translate(guild_id, "general", "no_description", default="無描述")
        localised = table.get(command.description, own)
        if command.parent is None:
            return self._translate(guild_id, "commands", command.name, "description", default=localised)
        return localised

    def _command_lines(self, guild_id: str, cog: commands.Cog, table: Dict[str, str]) -> List[str]:
        """One line per command of ``cog``, with every subcommand a user can type."""
        # A GroupCog's commands hang off its group, which get_app_commands() leaves out.
        group = getattr(cog, "app_command", None)
        roots = [group] if group is not None else cog.get_app_commands()

        lines: List[str] = []
        for root in roots:
            lines.append(f"`/{root.qualified_name}`: {self._describe(guild_id, root, table)}")
            if isinstance(root, app_commands.Group):
                lines.extend(
                    f"　`/{sub.qualified_name}`: {self._describe(guild_id, sub, table)}"
                    for sub in root.walk_commands()
                )
        return lines

    def _category_embeds(self, title: str, fields: List[Tuple[str, str]]) -> List[discord.Embed]:
        """Puts one category's fields on as few embeds as Discord's limits allow."""
        embeds = [self._create_embed_page(title, None)]
        for name, value in fields:
            current = embeds[-1]
            if current.fields and (
                len(current.fields) >= _MAX_FIELDS or len(current) + len(name) + len(value) > _EMBED_LIMIT
            ):
                current = self._create_embed_page(title, None)
                embeds.append(current)
            current.add_field(name=name, value=value, inline=False)
        return embeds

    def _build_help_pages(self, guild_id: str, title: str, description: str) -> List[Tuple[str, discord.Embed]]:
        """Every page of /help as ``(dropdown label, embed)``; the first is the introduction."""

        def category_name(key: str) -> str:
            return self._translate(guild_id, "commands", "help", "categories", key, default=_DEFAULT_CATEGORY_NAMES[key])

        language = self.lang_manager.get_server_lang(guild_id) if self.lang_manager else "en_US"
        table = self.slash_tables.get(language, {})
        category_of = {cog: key for key, cogs in CATEGORY_COGS.items() for cog in cogs}

        fields: Dict[str, List[Tuple[str, str]]] = {key: [] for key in CATEGORY_COGS}
        for cog_name, cog in self.bot.cogs.items():
            command_lines = self._command_lines(guild_id, cog, table)
            if not command_lines:
                continue

            cog_description = self._translate(
                guild_id,
                "system",
                cog_name.lower(),
                "description",
                default=cog.__doc__ or self._translate(guild_id, "general", "no_description", default="無描述")
            )
            field_name = f"**{cog_name}** ({' '.join(cog_description.split())})"
            if len(field_name) > 256:
                field_name = f"{field_name[:253]}..."

            fields[category_of.get(cog_name, "other")].extend(
                (field_name, chunk) for chunk in self._chunk_field_values(command_lines)
            )

        intro = self._build_talk_embed(guild_id)
        intro.set_footer(text=description[:200])
        pages: List[Tuple[str, discord.Embed]] = [(category_name("talk"), intro)]
        for key, category_fields in fields.items():
            if not category_fields:
                continue
            label = category_name(key)
            embeds = self._category_embeds(f"{title}｜{label}", category_fields)
            for number, embed in enumerate(embeds, start=1):
                suffix = f" ({number}/{len(embeds)})" if len(embeds) > 1 else ""
                pages.append((f"{label}{suffix}", embed))

        return pages[:_MAX_OPTIONS]

    @app_commands.command(name="help", description="Display all commands")
    async def help_command(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        if not self.lang_manager:
            self.lang_manager = LanguageManager.get_instance(self.bot)

        guild_id = str(interaction.guild_id) if interaction.guild_id else "0"

        title = self._translate(guild_id, "commands", "help", "help_title", default="指令幫助")
        description = self._translate(
            guild_id,
            "commands",
            "help",
            "help_description",
            default="顯示所有可用指令的詳細資訊"
        )

        try:
            pages = self._build_help_pages(guild_id, title, description)
            placeholder = self._translate(guild_id, "commands", "help", "select_placeholder", default="選擇要查看的指令分類")
            view = HelpView(pages, placeholder)
            view.message = await interaction.edit_original_response(embed=pages[0][1], view=view)

        except Exception as e:
            log.exception("Error building help response")
            asyncio.create_task(func.report_error(e, "building help response"))
            fallback_error = self._translate(
                guild_id,
                "commands",
                "help",
                "error_message",
                default="生成指令列表時發生錯誤，請稍後再試。"
            )
            await interaction.edit_original_response(content=fallback_error, embeds=[])

async def setup(bot):
    await bot.add_cog(HelpCog(bot))
