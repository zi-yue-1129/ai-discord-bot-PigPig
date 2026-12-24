"""Validate channel permission policies shared by the dashboard and Discord cogs."""

from typing import Any

GUILD_MODES = ("unrestricted", "whitelist", "blacklist")
CHANNEL_MODES = ("inherit", "story", "disabled")


def validate_guild_config(config: Any) -> None:
    """Validate the policy fields of an existing guild configuration.

    Missing fields are allowed for configurations written by older versions.

    Args:
        config: Decoded guild configuration.

    Raises:
        ValueError: A field cannot be interpreted as a safe channel policy.
    """
    if not isinstance(config, dict):
        raise ValueError("Guild config must be a JSON object")
    if config.get("mode", "unrestricted") not in GUILD_MODES:
        raise ValueError("Invalid guild mode")
    for field in ("whitelist", "blacklist"):
        channels = config.get(field, [])
        if not isinstance(channels, list) or not all(isinstance(channel, str) for channel in channels):
            raise ValueError(f"{field} must be a list of channel IDs")
    modes = config.get("channel_modes", {})
    if not isinstance(modes, dict) or any(mode not in CHANNEL_MODES for mode in modes.values()):
        raise ValueError("Invalid channel mode overrides")
    auto_response = config.get("auto_response", {})
    if not isinstance(auto_response, dict) or any(not isinstance(value, bool) for value in auto_response.values()):
        raise ValueError("Invalid auto-response settings")
    for field in ("auto_response_settings", "system_prompts"):
        if not isinstance(config.get(field, {}), dict):
            raise ValueError(f"{field} must be a JSON object")


def migrate_server_modules(config: dict[str, Any]) -> None:
    """Move legacy prompt modules to the location the bot and dashboard share.

    Args:
        config: An in-memory guild configuration. Canonical overrides take precedence.

    Raises:
        ValueError: A legacy or canonical module mapping is malformed.
    """
    prompts = config.get("system_prompts", {})
    if "modules" not in prompts:
        return
    legacy = prompts.get("modules") or {}
    server_level = prompts.get("server_level") or {}
    if not isinstance(legacy, dict) or not isinstance(server_level, dict):
        raise ValueError("Invalid server prompt module configuration")
    canonical = server_level.get("modules") or {}
    if not isinstance(canonical, dict):
        raise ValueError("Invalid server prompt module configuration")
    server_level["modules"] = {**legacy, **canonical}
    prompts["server_level"] = server_level
    del prompts["modules"]


def replace_direct_prompt(level: dict[str, Any], content: str) -> None:
    """Replace a level's personality with a new direct prompt.

    A later module edit can refine this new personality. Earlier module edits
    and appended text belong to the previous direct personality.
    """
    for field in ("content", "modules", "custom_modules", "override_modules", "append_content"):
        level.pop(field, None)
    level["prompt"] = content
