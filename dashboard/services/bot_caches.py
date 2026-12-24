"""Dropping what the running bot keeps in memory of data the dashboard just changed on disk."""

from __future__ import annotations

from typing import Any


async def forget_member(bot: Any, user_id: str, *, erased: bool) -> None:
    """Makes the bot read a member's memory from the database again.

    Without this its replies keep using the old copy for several minutes.

    Args:
        bot: The running bot.
        user_id: The member whose stored memory changed.
        erased: Whether the memory was deleted; then recalled fragments are dropped too.
    """
    context_manager = getattr(getattr(bot, "orchestrator", None), "context_manager", None)
    procedural = getattr(context_manager, "procedural_provider", None)
    if procedural is not None:
        await procedural.invalidate(user_id)
    episodic = getattr(context_manager, "episodic_provider", None)
    if erased and episodic is not None and user_id.isdigit():
        episodic.forget_user(int(user_id))


def clear_prompt_cache(bot: Any, guild_id: str) -> None:
    """Drops a guild's composed system prompts, which are otherwise reused for up to an hour."""
    # Each cog has its own manager, and each manager its own cache.
    for cog_name in ("SystemPromptManagerCog", "SystemPromptCommands"):
        manager = getattr(bot.get_cog(cog_name), "manager", None)
        if manager is not None:
            manager.clear_cache(guild_id)
