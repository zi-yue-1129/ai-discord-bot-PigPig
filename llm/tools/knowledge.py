"""Knowledge tools for managing guild and channel level memories.

This module provides tools for the LLM to store and update shared information
like inside jokes, relationships, aliases, and special events.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Type
from pydantic import BaseModel, Field
from langchain_core.tools import BaseTool

import discord
from function import func
from addons.confirm import ask_member, member_text
from addons.logging import get_logger
from addons.visibility import current_member

logger = get_logger(server_id="Bot", source="llm.tools.knowledge")

# The same permission /knowledge save and /knowledge clear need.
_NOT_ADMIN = (
    "Refused: only a server administrator can change shared knowledge. "
    "Mention this only if the user asked for the change."
)
_ASKED = (
    "Posted the change with a Confirm button. Nothing changes until the administrator who asked presses it; "
    "tell them so."
)


def _is_admin(member: Any) -> bool:
    return bool(getattr(getattr(member, "guild_permissions", None), "administrator", False))


async def _ask_admin(runtime: Any, question: str, change: Any, details: str = "") -> str:
    """Posts a Confirm button for ``change`` when the asker is an administrator; it runs when they press it."""
    message = runtime.message
    guild = getattr(message, "guild", None)
    if guild is None or not _is_admin(message.author):
        return _NOT_ADMIN

    async def on_confirm() -> str:
        # Checked again: they may have lost the permission while the question was open.
        if not _is_admin(await current_member(guild, message.author.id)):
            return member_text(runtime.bot, str(guild.id), "no_permission")
        return await change()

    await ask_member(runtime.bot, message, question, on_confirm, details)
    return _ASKED


class UpdateKnowledgeInput(BaseModel):
    """Input for updating knowledge."""
    new_information: str = Field(description="The new cultural fact or information to add/update.")
    category: str = Field(
        default="general", 
        description="Category of information: 'inside_joke', 'relationship', 'alias', 'special_event', or 'general'."
    )

class UpdateGuildKnowledgeTool(BaseTool):
    """Tool to update knowledge shared across the entire server."""
    name: str = "update_guild_knowledge"
    description: str = "Record or update facts, memes, or culture for the ENTIRE SERVER. Use when information affects everyone in the guild. Server administrators only: they are asked to confirm with a button first."
    args_schema: Type[BaseModel] = UpdateKnowledgeInput
    runtime: Optional[Any] = None

    def _run(self, new_information: str, category: str = "general") -> str:
        """Synchronous run (not used)."""
        raise NotImplementedError("Use _arun")

    async def _arun(self, new_information: str, category: str = "general") -> str:
        """Update guild-level knowledge."""
        if not self.runtime or not self.runtime.message:
            return "Error: Runtime context missing."

        guild = self.runtime.message.guild
        if not guild:
            return "Error: This tool can only be used within a Discord Server (Guild)."

        bot = self.runtime.bot
        cog = bot.get_cog("UserDataCog")
        if not cog:
            return "Error: UserDataCog not loaded."

        try:
            return await _ask_admin(self.runtime, "update_guild", lambda: cog._save_knowledge_data(
                target_type="guild",
                target_id=str(guild.id),
                content=new_information,
                category=category,
                context=self.runtime.message
            ), new_information)
        except Exception as e:
            logger.error(f"update_guild_knowledge tool failed: {e}")
            return f"Error updating guild knowledge: {str(e)}"

class UpdateChannelKnowledgeTool(BaseTool):
    """Tool to update knowledge specific to the current channel."""
    name: str = "update_channel_knowledge"
    description: str = "Record or update facts, rules, or culture for the CURRENT CHANNEL only. Use for channel-specific nicknames or local context. Server administrators only: they are asked to confirm with a button first."
    args_schema: Type[BaseModel] = UpdateKnowledgeInput
    runtime: Optional[Any] = None

    def _run(self, new_information: str, category: str = "general") -> str:
        """Synchronous run (not used)."""
        raise NotImplementedError("Use _arun")

    async def _arun(self, new_information: str, category: str = "general") -> str:
        """Update channel-level knowledge."""
        if not self.runtime or not self.runtime.message:
            return "Error: Runtime context missing."

        channel = self.runtime.message.channel
        bot = self.runtime.bot
        cog = bot.get_cog("UserDataCog")
        if not cog:
            return "Error: UserDataCog not loaded."

        try:
            return await _ask_admin(self.runtime, "update_channel", lambda: cog._save_knowledge_data(
                target_type="channel",
                target_id=str(channel.id),
                content=new_information,
                category=category,
                context=self.runtime.message
            ), new_information)
        except Exception as e:
            logger.error(f"update_channel_knowledge tool failed: {e}")
            return f"Error updating channel knowledge: {str(e)}"

class ClearKnowledgeInput(BaseModel):
    """Input for clearing knowledge."""
    dummy: Optional[str] = Field(default=None, description="Dummy argument, leave empty.")

class ClearGuildKnowledgeTool(BaseTool):
    """Tool to clear all knowledge shared across the entire server."""
    name: str = "clear_guild_knowledge"
    description: str = "Clear all recorded facts, memes, or culture for the ENTIRE SERVER. Use only when explicitly asked to forget server knowledge. Server administrators only: they are asked to confirm with a button first."
    args_schema: Type[BaseModel] = ClearKnowledgeInput
    runtime: Optional[Any] = None

    def _run(self, dummy: Optional[str] = None) -> str:
        """Synchronous run (not used)."""
        raise NotImplementedError("Use _arun")

    async def _arun(self, dummy: Optional[str] = None) -> str:
        """Clear guild-level knowledge."""
        if not self.runtime or not self.runtime.message:
            return "Error: Runtime context missing."

        guild = self.runtime.message.guild
        if not guild:
            return "Error: This tool can only be used within a Discord Server (Guild)."

        bot = self.runtime.bot
        cog = bot.get_cog("UserDataCog")
        if not cog:
            return "Error: UserDataCog not loaded."

        try:
            return await _ask_admin(self.runtime, "clear_guild", lambda: cog._clear_knowledge_data(
                target_type="guild",
                target_id=str(guild.id),
            ))
        except Exception as e:
            from addons.logging import get_logger
            local_logger = get_logger(server_id=str(guild.id), source="llm.tools.knowledge")
            local_logger.error(f"clear_guild_knowledge tool failed: {e}")
            return f"Error clearing guild knowledge: {str(e)}"

class ClearChannelKnowledgeTool(BaseTool):
    """Tool to clear knowledge specific to the current channel."""
    name: str = "clear_channel_knowledge"
    description: str = "Clear all recorded facts, rules, or culture for the CURRENT CHANNEL only. Use only when explicitly asked to forget channel knowledge. Server administrators only: they are asked to confirm with a button first."
    args_schema: Type[BaseModel] = ClearKnowledgeInput
    runtime: Optional[Any] = None

    def _run(self, dummy: Optional[str] = None) -> str:
        """Synchronous run (not used)."""
        raise NotImplementedError("Use _arun")

    async def _arun(self, dummy: Optional[str] = None) -> str:
        """Clear channel-level knowledge."""
        if not self.runtime or not self.runtime.message:
            return "Error: Runtime context missing."

        channel = self.runtime.message.channel
        guild = getattr(self.runtime.message, "guild", None)
        bot = self.runtime.bot
        cog = bot.get_cog("UserDataCog")
        if not cog:
            return "Error: UserDataCog not loaded."

        try:
            return await _ask_admin(self.runtime, "clear_channel", lambda: cog._clear_knowledge_data(
                target_type="channel",
                target_id=str(channel.id),
            ))
        except Exception as e:
            from addons.logging import get_logger
            guild_id = str(guild.id) if guild else "Bot"
            local_logger = get_logger(server_id=guild_id, source="llm.tools.knowledge")
            local_logger.error(f"clear_channel_knowledge tool failed: {e}")
            return f"Error clearing channel knowledge: {str(e)}"

def get_tools(runtime: Any) -> list:
    """Discovery function for the tools factory."""
    return [
        UpdateGuildKnowledgeTool(runtime=runtime),
        UpdateChannelKnowledgeTool(runtime=runtime),
        ClearGuildKnowledgeTool(runtime=runtime),
        ClearChannelKnowledgeTool(runtime=runtime),
    ]

class KnowledgeTools:
    """Wrapper class for discovering knowledge management tools.
    Supported by the factory but get_tools() is preferred.
    """
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def get_tools(self) -> list:
        """Return list of knowledge tools with shared runtime."""
        return get_tools(self.runtime)
