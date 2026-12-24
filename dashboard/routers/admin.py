"""Bot Owner admin API routes for the dashboard."""

from __future__ import annotations

import math
import os
import tempfile
import time
import platform
import psutil
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
import aiosqlite
from pathlib import Path
from fastapi import Query


from addons.logging import get_logger
from addons.memory_locks import user_memory_lock
from addons.tokens import tokens
from dashboard.middleware.permission import require_owner
from dashboard.middleware.rate_limit import enforce_api_limit, read_json_limited
from dashboard.services.bot_caches import forget_member
from dashboard.services.frontend_origins import DEFAULT_FRONTEND_ORIGIN, is_http_origin
from dashboard.services.member_stats import delete_member_stats
from function import ROOT_DIR

log = get_logger(server_id="Bot", source=__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(enforce_api_limit)])

_START_TIME = time.time()


def _get_bot(request: Request):
    """Retrieve bot instance from app state."""
    return request.app.state.bot


def _get_stats(request: Request):
    """Retrieve stats collector from app state."""
    return request.app.state.stats_collector


# ── Bot Status ────────────────────────────────────────────────────────

@router.get("/status")
async def bot_status(
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Return real-time bot status information."""
    bot = _get_bot(request)
    latency_ms = round(bot.latency * 1000, 2) if bot.latency else 0
    uptime = time.time() - _START_TIME
    process = psutil.Process(os.getpid())
    mem = process.memory_info()

    return JSONResponse({
        "status": "online" if bot.is_ready() else "connecting",
        "latency_ms": latency_ms,
        "uptime_seconds": round(uptime, 1),
        "guilds": len(bot.guilds),
        "users": sum(g.member_count or 0 for g in bot.guilds),
        "memory_mb": round(mem.rss / 1024 / 1024, 1),
        "python_version": platform.python_version(),
        "bot_name": str(bot.user) if bot.user else "Unknown",
        "bot_id": str(bot.user.id) if bot.user else "0",
    })


# ── Guild List ────────────────────────────────────────────────────────

@router.get("/guilds")
async def list_guilds(
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Return all guilds the bot is connected to."""
    bot = _get_bot(request)
    guilds = []
    for g in bot.guilds:
        guilds.append({
            "id": str(g.id),
            "name": g.name,
            "member_count": g.member_count,
            "icon": str(g.icon.url) if g.icon else None,
            "owner_id": str(g.owner_id) if g.owner_id else None,
        })
    return JSONResponse({"guilds": guilds})


# ── Config CRUD ───────────────────────────────────────────────────────

_ALLOWED_CONFIGS = {"base", "llm", "memory", "music"}

_CONFIG_ALLOWED_KEYS: dict[str, set[str]] = {
    "base": {
        "prefix", "activity", "ipc_server", "version", "logging", "dashboard",
        "rate_limits", "auto_response", "community", "reminders",
        "backup",
    },
    "llm": {
        "model_priorities", "google_search_agent", "image_model",
        "llm_call_timeout", "llm_first_token_timeout", "info_model_call_timeout", "reasoning_optimization_prompt", "ollama_url", "vllm_url",
        "max_output_tokens", "openai_endpoints", "tool_groups", "info_agent_max_tool_calls",
        "info_agent_max_identical_calls", "vllm_enable_thinking",
    },
    "memory": {
        "enabled", "procedural_cache_ttl", "procedural_data_path", "episodic_data_path",
        "vector_store_type", "qdrant_url", "qdrant_api_key", "qdrant_collection_name",
        "embedding_provider", "embedding_model_name", "embedding_dim",
        "ollama_url", "vllm_url", "provider_options", "vector_search_k", "keyword_search_k",
        "fetch_batch_size", "process_batch_size",
        "message_threshold", "time_threshold", "processing_concurrency", "processing_delay",
        "procedural_max_cache_size", "episodic_recent_ttl", "episodic_recent_max",
        "short_term_limit", "short_term_trim_step",
    },
    "music": {
        "music_temp_base", "ffmpeg", "youtube_cookies_path",
        "ai", "autoplay", "library", "lyrics", "sources", "streaming",
    },
}


def _config_path(file: str) -> str:
    """Resolve config file path from its base name."""
    config_root = os.getenv("CONFIG_ROOT", "configs")
    return os.path.join(ROOT_DIR, config_root, f"{file}.yaml")


@router.get("/config/{file}")
async def read_config(
    file: str,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Read a YAML configuration file."""
    if file not in _ALLOWED_CONFIGS:
        raise HTTPException(status_code=400, detail=f"Unknown config: {file}")
    path = _config_path(file)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Config file not found: {file}")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    # Mask sensitive API keys
    _mask_secrets(data)
    return JSONResponse({"file": file, "config": data})


@router.put("/config/{file}")
async def write_config(
    file: str,
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Write/update a YAML configuration file (merge-based: only submitted top-level keys are overwritten)."""
    if file not in _ALLOWED_CONFIGS:
        raise HTTPException(status_code=400, detail=f"Unknown config: {file}")
    body = await read_json_limited(request)
    config_data = body.get("config")
    if config_data is None:
        raise HTTPException(status_code=400, detail="Missing 'config' in request body")

    if not isinstance(config_data, dict):
        raise HTTPException(status_code=400, detail="'config' must be a JSON object (dict)")

    allowed = _CONFIG_ALLOWED_KEYS.get(file, set())
    unknown = set(config_data.keys()) - allowed
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown keys for config '{file}': {sorted(unknown)}. Allowed: {sorted(allowed)}",
        )

    if file == "llm" and "openai_endpoints" in config_data:
        # The bot refuses to start on a malformed section, so refuse to save one. Imported here
        # because the settings module is replaced wholesale by some dashboard tests.
        from addons.settings import parse_openai_endpoints

        try:
            parse_openai_endpoints(config_data["openai_endpoints"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if file == "llm":
        # A budget below 1 makes the bot fail to build its info agent, which breaks every chat.
        for budget_key in ("info_agent_max_tool_calls", "info_agent_max_identical_calls"):
            if budget_key in config_data:
                value = config_data[budget_key]
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise HTTPException(status_code=400, detail=f"'{budget_key}' must be a whole number of at least 1")

    if file == "memory":
        # Either limit unusable makes the bot fail when it builds the episodic provider, so it cannot start.
        if "episodic_recent_ttl" in config_data:
            ttl = config_data["episodic_recent_ttl"]
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
                raise HTTPException(status_code=400, detail="'episodic_recent_ttl' must be a number of seconds above 0")
        if "episodic_recent_max" in config_data:
            limit = config_data["episodic_recent_max"]
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise HTTPException(status_code=400, detail="'episodic_recent_max' must be a whole number of at least 1")

    path = _config_path(file)

    # Merge: read existing config, overwrite only the submitted top-level keys.
    # This ensures unsubmitted keys (e.g. deeply nested fields not shown in the GUI) are preserved.
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = yaml.safe_load(f)
        if not isinstance(existing, dict):
            raise ValueError("Configuration must be a mapping")
    except FileNotFoundError:
        existing = {}
    except (OSError, ValueError, yaml.YAMLError):
        log.error(f"Could not read existing config '{file}.yaml'", exc_info=True)
        raise HTTPException(status_code=500, detail="Existing configuration is unreadable; nothing was saved")

    _restore_masked(config_data, existing)
    existing.update(config_data)
    if file == "base":
        _check_dashboard_section(existing)

    try:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                yaml.safe_dump(existing, f, default_flow_style=False, allow_unicode=True)
                f.flush()
                os.fsync(f.fileno())
            _check_loadable(file, tmp_path)
            os.replace(tmp_path, path)
        finally:
            Path(tmp_path).unlink(missing_ok=True)
    except OSError as exc:
        log.error(f"Failed to write config '{file}.yaml': {exc}")
        raise HTTPException(status_code=500, detail="Failed to write configuration file")

    log.info(f"Config '{file}.yaml' updated by user {user.get('sub')}")
    return JSONResponse({"detail": f"{file}.yaml updated successfully"})


def _check_dashboard_section(config: dict[str, Any]) -> None:
    """Refuses dashboard settings that would lock everybody out of the dashboard."""
    section = config.get("dashboard", {})
    if not isinstance(section, dict):
        raise HTTPException(status_code=400, detail="'dashboard' must be a mapping")
    origins = section.get("cors_origins", [DEFAULT_FRONTEND_ORIGIN])
    if (
        not isinstance(origins, list)
        or not origins
        or not all(is_http_origin(origin) for origin in origins)
    ):
        raise HTTPException(
            status_code=400, detail="'dashboard.cors_origins' must contain HTTP(S) origins like https://example.com"
        )
    port = section.get("port", 8005)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="'dashboard.port' must be a whole number from 1 to 65535")


def _check_loadable(file: str, path: str) -> None:
    """Builds the bot's own config object from a written file, as the next start will.

    Raises:
        HTTPException: 400 when the bot could not start with this file.
    """
    # Imported here because the settings module is replaced wholesale by some dashboard tests.
    from addons.rate_limiter import RateLimiter
    from addons.settings import BaseConfig, LLMConfig, MemoryConfig, MusicConfig

    config_class = {"base": BaseConfig, "llm": LLMConfig, "memory": MemoryConfig, "music": MusicConfig}[file]
    try:
        config = config_class(path)
        if file == "base":
            RateLimiter.from_config(config.rate_limits)
        _check_runtime_settings(file, config)
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"The bot could not start with this {file}.yaml, so it was not saved: {exc}"
        ) from exc


def _check_runtime_settings(file: str, config: Any) -> None:
    """Validate loaded fields consumed directly by startup components.

    The config constructors leave some fields untyped. Check their consumers'
    constraints without opening databases, starting threads or contacting services.

    Args:
        file: Name of the configuration file.
        config: Loaded configuration object.

    Raises:
        ValueError: A setting cannot be used safely by a startup component.
    """
    if file == "base":
        for field in ("ipc_server", "auto_response", "community", "reminders", "backup"):
            if not isinstance(getattr(config, field), dict):
                raise ValueError(f"'{field}' must be a mapping")
        for field in ("welcome", "birthday", "weekly", "playing", "quotes"):
            if config.community.get(field) is not None and not isinstance(config.community[field], dict):
                raise ValueError(f"'community.{field}' must be a mapping")
        if not isinstance(config.prefix, str) and not (
            isinstance(config.prefix, list) and all(isinstance(prefix, str) for prefix in config.prefix)
        ):
            raise ValueError("'prefix' must be text or a list of strings")
        if not isinstance(config.dashboard.get("host", "0.0.0.0"), str):
            raise ValueError("'dashboard.host' must be text")
        async_logging = config.logging["async"]
        if int(async_logging["batch_size"]) < 1 or not 0 < float(async_logging["flush_interval"]) < math.inf:
            raise ValueError("Logging batch size and flush interval must be positive")
        if not isinstance(config.logging["console"]["level"], str):
            raise ValueError("Logging level must be text")
    elif file == "memory":
        for field in ("short_term_limit", "processing_concurrency", "embedding_dim", "episodic_recent_max"):
            value = getattr(config, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"'{field}' must be a positive integer")
        if config.short_term_trim_step is not None:
            int(config.short_term_trim_step)
        if config.procedural_max_cache_size < 0 or config.episodic_max_cache_size < 0:
            raise ValueError("Memory cache sizes must be non-negative")
        for field in ("procedural_cache_ttl", "processing_delay"):
            if not 0 <= getattr(config, field) < math.inf:
                raise ValueError(f"'{field}' must be finite and non-negative")
        if not 0 < config.episodic_recent_ttl < math.inf:
            raise ValueError("'episodic_recent_ttl' must be finite and positive")
        for field in ("procedural_data_path", "episodic_data_path"):
            value = getattr(config, field)
            if not isinstance(value, str) or not value or "\x00" in value:
                raise ValueError(f"'{field}' must be a nonempty path")
        if config.provider_options is not None and not isinstance(config.provider_options, dict):
            raise ValueError("'provider_options' must be a mapping")
    elif file == "music":
        for field, value in (
            ("music_temp_base", config.music_temp_base),
            ("autoplay.database_path", config.autoplay.database_path),
            ("library.database_path", config.library.database_path),
        ):
            if not isinstance(value, str) or not value or "\x00" in value:
                raise ValueError(f"'{field}' must be a nonempty path")
        if not isinstance(config.ffmpeg, dict):
            raise ValueError("'ffmpeg' must be a mapping")


_MASK = "****"


def _is_secret_key(key: Any) -> bool:
    """Whether a config field holds a secret, judged by its name."""
    name = str(key).lower().replace("keyword", "")
    return not name.endswith("_env") and any(kw in name for kw in ("key", "secret", "token", "password"))


def _mask(value: str) -> str:
    """The form of a secret shown on the page; a short one shows nothing of itself."""
    if not value:
        return value
    return value[:4] + _MASK + value[-4:] if len(value) > 8 else _MASK


def _restore_masked(new: Any, old: Any, secret: bool = False) -> Any:
    """Puts the stored secrets back where the page returned their masked form.

    Args:
        new: The submitted value; mappings and lists are changed in place.
        old: The stored value at the same place.
        secret: Whether the value belongs to a secret field.

    Returns:
        The value to store.

    Raises:
        HTTPException: 400 when a masked value has no stored secret it stands for.
    """
    if isinstance(new, dict):
        stored = old if isinstance(old, dict) else {}
        for key, value in new.items():
            new[key] = _restore_masked(value, stored.get(key), _is_secret_key(key))
    elif isinstance(new, list):
        stored = old if isinstance(old, list) else []
        for i, value in enumerate(new):
            candidate = stored[i] if i < len(stored) else None
            if secret and isinstance(value, str) and (len(new) != len(stored) or value != _mask(str(candidate))):
                # Entries were added, removed or reordered: find the one secret this mask stands for.
                matches = {s for s in stored if isinstance(s, str) and _mask(s) == value}
                candidate = matches.pop() if len(matches) == 1 else None
            new[i] = _restore_masked(value, candidate, secret)
    elif secret and isinstance(new, str) and _MASK in new:
        if isinstance(old, str) and new in (old, _mask(old)):
            return old
        raise HTTPException(status_code=400, detail="A hidden secret was changed or moved; enter it in full")
    return new


def _mask_secrets(data: Any, depth: int = 0) -> None:
    """Recursively mask values that look like API keys.

    Fields ending in ``_env`` hold the name of an environment variable, not a secret, so
    they stay readable (masking them would corrupt the name when the page saves it back).
    """
    if depth > 10:
        return
    if isinstance(data, list):
        for item in data:
            _mask_secrets(item, depth + 1)
        return
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if _is_secret_key(key) and isinstance(value, str):
            data[key] = _mask(value)
        elif _is_secret_key(key) and isinstance(value, list):
            data[key] = [_mask(item) if isinstance(item, str) else item for item in value]
            _mask_secrets(data[key], depth + 1)
        else:
            _mask_secrets(value, depth + 1)


# ── Update Management ────────────────────────────────────────────────

@router.post("/update/check")
async def check_update(
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Check for available version updates."""
    try:
        from addons.update import VersionChecker
        from addons.settings import update_config
        checker = VersionChecker(update_config.github)
        result = await checker.check_for_updates()
        current = checker.get_current_version()
        return JSONResponse({
            "current_version": current,
            "latest_version": result.get("latest_version", current),
            "update_available": result.get("latest_version", current) != current,
            "release_notes": result.get("release_notes", ""),
        })
    except Exception as e:
        log.error(f"Update check failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/update/execute")
async def execute_update(
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Refuse to update: only the bot command can run an update."""
    raise HTTPException(
        status_code=501,
        detail="The dashboard cannot run updates. Use the /update_now command in Discord instead.",
    )


# ── User Management (Bot Owner) ───────────────────────────────────────

_PROCEDURAL_DB = Path(ROOT_DIR) / "data" / "memory" / "procedural.db"
_EPISODIC_DB = Path(ROOT_DIR) / "data" / "memory" / "episodic.db"


@router.get("/users")
async def list_users(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    search: str = Query(default=""),
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """List all users with procedural memory data (Bot Owner only)."""
    if not _PROCEDURAL_DB.exists():
        return JSONResponse({"users": [], "total": 0})

    try:
        async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
            db.row_factory = aiosqlite.Row
            if search:
                pattern = f"%{search}%"
                cursor = await db.execute(
                    """
                    SELECT discord_id, discord_name, display_names, created_at,
                           CASE WHEN procedural_memory IS NOT NULL THEN 1 ELSE 0 END as has_memory
                    FROM users
                    WHERE discord_name LIKE ? OR display_names LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (pattern, pattern, limit, offset),
                )
                count_cursor = await db.execute(
                    "SELECT COUNT(*) FROM users WHERE discord_name LIKE ? OR display_names LIKE ?",
                    (pattern, pattern),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT discord_id, discord_name, display_names, created_at,
                           CASE WHEN procedural_memory IS NOT NULL THEN 1 ELSE 0 END as has_memory
                    FROM users
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                )
                count_cursor = await db.execute("SELECT COUNT(*) FROM users")

            rows = await cursor.fetchall()
            total = (await count_cursor.fetchone())[0]

    except Exception as exc:
        log.error(f"list_users failed: {exc}")
        raise HTTPException(status_code=503, detail="Memory database unavailable")

    import json as _json
    users_out = []
    for row in rows:
        display_names = []
        try:
            display_names = _json.loads(row["display_names"] or "[]")
        except Exception:
            pass
        users_out.append({
            "discord_id": row["discord_id"],
            "discord_name": row["discord_name"],
            "display_names": display_names,
            "created_at": row["created_at"],
            "has_memory": bool(row["has_memory"]),
        })

    return JSONResponse({"users": users_out, "total": total, "limit": limit, "offset": offset})


@router.get("/users/{user_id}")
async def get_user_detail(
    user_id: str,
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Get full memory details for a specific user (Bot Owner only)."""
    if not _PROCEDURAL_DB.exists():
        raise HTTPException(status_code=404, detail="Memory database not found")

    import json as _json
    
    user_row = None
    stats_rows = []
    try:
        async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
            db.row_factory = aiosqlite.Row

            user_cursor = await db.execute(
                "SELECT discord_id, discord_name, display_names, procedural_memory, user_background, created_at "
                "FROM users WHERE discord_id = ?",
                (user_id,),
            )
            user_row = await user_cursor.fetchone()

            stats_cursor = await db.execute(
                "SELECT guild_id, total_messages, streak_days, last_active_at, first_message_at, top_channels "
                "FROM user_stats WHERE user_id = ? ORDER BY total_messages DESC",
                (user_id,),
            )
            stats_rows = await stats_cursor.fetchall()

        # Enrichment: Fetch episodic memory summaries if episodic db exists
        channel_memories = {}
        if _EPISODIC_DB.exists():
            try:
                async with aiosqlite.connect(str(_EPISODIC_DB)) as edb:
                    edb.row_factory = aiosqlite.Row
                    # Resolve name-based top_channels keys to IDs for episodic enrichment
                    bot = request.app.state.bot
                    all_channel_ids = set()
                    
                    for srow in stats_rows:
                        try:
                            tc = _json.loads(srow["top_channels"] or "{}")
                            gid = srow["guild_id"]
                            
                            # Cache guild channel map for resolution
                            guild = bot.get_guild(int(gid))
                            name_map = {}
                            if guild:
                                name_map = {c.name: str(c.id) for c in guild.channels}
                                
                            for key in tc.keys():
                                if key.isdigit():
                                    all_channel_ids.add(key)
                                elif key in name_map:
                                    all_channel_ids.add(name_map[key])
                        except:
                            continue
                    
                    if all_channel_ids:
                        placeholders = ",".join(["?"] * len(all_channel_ids))
                        m_cursor = await edb.execute(
                            f"SELECT channel_id, last_summary_text FROM channel_memory_state WHERE channel_id IN ({placeholders})",
                            list(all_channel_ids)
                        )
                        mrows = await m_cursor.fetchall()
                        for mrow in mrows:
                            channel_memories[str(mrow["channel_id"])] = mrow["last_summary_text"]
            except Exception as e:
                log.warning(f"Failed to fetch episodic enrichment: {e}")

    except Exception as exc:
        log.error(f"get_user_detail failed for {user_id}: {exc}")
        raise HTTPException(status_code=503, detail="Memory database unavailable")

    if user_row is None:
        raise HTTPException(status_code=404, detail="User not found")

    display_names = []
    try:
        display_names = _json.loads(user_row["display_names"] or "[]")
    except Exception:
        pass

    guild_stats = []
    for row in stats_rows:
        # For memories dictionary, handle potential name keys using the same defensive logic
        tc = {}
        try:
            tc = _json.loads(row["top_channels"] or "{}")
        except:
            pass
            
        memories = {}
        bot = request.app.state.bot
        guild = bot.get_guild(int(row["guild_id"]))
        name_map = {c.name: str(c.id) for c in guild.channels} if guild else {}
        
        for key in tc.keys():
            cid = None
            if key.isdigit():
                cid = key
            elif key in name_map:
                cid = name_map[key]
                
            if cid and cid in channel_memories:
                memories[key] = channel_memories[cid]
        
        guild_stats.append({
            "guild_id": row["guild_id"],
            "guild_name": guild.name if guild else f"Unknown ({row['guild_id']})",
            "total_messages": row["total_messages"],
            "streak_days": row["streak_days"],
            "last_active_at": row["last_active_at"],
            "first_message_at": row["first_message_at"],
            "channel_memories": memories
        })

    return JSONResponse({
        "discord_id": user_row["discord_id"],
        "discord_name": user_row["discord_name"],
        "display_names": display_names,
        "procedural_memory": user_row["procedural_memory"],
        "user_background": user_row["user_background"],
        "created_at": user_row["created_at"],
        "guild_stats": guild_stats,
    })


@router.delete("/users/{user_id}/memory")
async def admin_delete_user_memory(
    user_id: str,
    request: Request,
    user: dict = Depends(require_owner),
) -> JSONResponse:
    """Delete all memory data for a specific user (Bot Owner only)."""
    body: dict = await read_json_limited(request)
    if not body.get("confirm"):
        raise HTTPException(status_code=400, detail="Requires {'confirm': true}")

    deleted: dict[str, int] = {}
    stats_db = Path(ROOT_DIR) / "data" / "stats" / "stats.db"

    async with user_memory_lock(user_id):
        if _PROCEDURAL_DB.exists():
            try:
                async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
                    c = await db.execute("DELETE FROM users WHERE discord_id = ?", (user_id,))
                    deleted["procedural_users"] = c.rowcount
                    deleted.update(await delete_member_stats(db, user_id))
                    await db.commit()
            except Exception as exc:
                log.error(f"admin_delete_user_memory failed for {user_id}: {exc}")
                raise HTTPException(status_code=503, detail="Failed to delete user memory")

        if stats_db.exists():
            try:
                async with aiosqlite.connect(str(stats_db)) as db:
                    c = await db.execute("DELETE FROM message_events WHERE user_id = ?", (user_id,))
                    deleted["message_events"] = c.rowcount
                    c = await db.execute("DELETE FROM command_events WHERE user_id = ?", (user_id,))
                    deleted["command_events"] = c.rowcount
                    await db.commit()
            except Exception as exc:
                log.warning(f"admin stats deletion failed for {user_id}: {exc}")

        # Delete vectors from Qdrant (admin-only; affects channel memory continuity)
        bot = request.app.state.bot
        vectors_failed = False
        vector_manager = getattr(bot, "vector_manager", None)
        if vector_manager and getattr(vector_manager, "store", None):
            try:
                await vector_manager.store.delete_vectors_by_user(user_id)
                deleted["qdrant_vectors"] = -1  # count not available from Qdrant API
                log.info(f"Qdrant vectors deleted for user {user_id}")
            except Exception as exc:
                log.warning(f"Qdrant vector deletion failed for {user_id}: {exc}")
                vectors_failed = True

        # What the running bot recalled or cached of this member must go too, not just the stored vectors
        await forget_member(bot, user_id, erased=True)
    if vectors_failed:
        raise HTTPException(
            status_code=503,
            detail="The member's profile was deleted, but their conversation memories could not be. Please try again.",
        )

    log.info(f"Admin GDPR deletion for user {user_id} by owner: {deleted}")
    return JSONResponse({"detail": "User memory deleted", "user_id": user_id, "deleted_rows": deleted})

