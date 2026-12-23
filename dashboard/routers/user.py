"""General user API routes for the dashboard.

Provides self-service endpoints for any authenticated Discord user.
All endpoints strictly scope data access to the requesting user's own records.

Endpoints:
    GET    /api/user/stats                  — Personal usage statistics
    GET    /api/user/memory/procedural      — Personal procedural memory
    GET    /api/user/memory/episodic        — Personal episodic memory snippets
    DELETE /api/user/memory                 — Delete all personal memory (GDPR)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from addons.logging import get_logger
from addons.memory_locks import user_memory_lock
from addons.visibility import can_read
from dashboard.middleware.permission import get_current_user
from dashboard.middleware.rate_limit import enforce_api_limit, read_json_limited
from dashboard.services.bot_caches import forget_member
from dashboard.services.member_stats import delete_member_stats
from function import ROOT_DIR
from llm.memory.source_label import drop_unknown_tags

log = get_logger(server_id="Bot", source=__name__)
router = APIRouter(prefix="/api/user", tags=["user"], dependencies=[Depends(enforce_api_limit)])

# Longest text a member may store by hand in one memory field: it goes into every prompt of the
# conversations they take part in.
MAX_MEMORY_CHARS = 4000

_PROCEDURAL_DB = Path(ROOT_DIR) / "data" / "memory" / "procedural.db"
_EPISODIC_DB   = Path(ROOT_DIR) / "data" / "memory" / "episodic.db"

from addons.settings import memory_config


# ── Personal Statistics ───────────────────────────────────────────────

@router.get("/stats")
async def user_stats(
    request: Request,
    period: str = "30d",
    user: dict[str, Any] = Depends(get_current_user),
) -> JSONResponse:
    """Return personal usage statistics for the authenticated user."""
    user_id: str = user["sub"]
    stats_collector = request.app.state.stats_collector
    bot = request.app.state.bot

    try:
        data = await stats_collector.get_user_stats(user_id, period)
        
        # Resolve guild names
        for g_entry in data.get("guild_breakdown", []):
            guild = bot.get_guild(int(g_entry["guild_id"]))
            g_entry["guild_name"] = guild.name if guild else f"Unknown ({g_entry['guild_id']})"

        # Resolve channel names only while the member can still read the channel.
        visible_channels = []
        for c_entry in data.get("channel_breakdown", []):
            channel = bot.get_channel(int(c_entry["channel_id"]))
            guild = getattr(channel, "guild", None)
            if guild is None or str(guild.id) != str(c_entry["guild_id"]):
                continue
            if can_read(channel, guild.get_member(int(user_id))):
                c_entry["channel_name"] = channel.name
                c_entry["guild_name"] = guild.name
                visible_channels.append(c_entry)
        data["channel_breakdown"] = visible_channels

        return JSONResponse(data)
    except Exception as e:
        log.error(f"User stats error for {user_id}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Procedural Memory ─────────────────────────────────────────────────

@router.get("/memory/procedural")
async def get_procedural_memory(
    user: dict[str, Any] = Depends(get_current_user),
) -> JSONResponse:
    """Return the authenticated user's procedural memory (preferences).

    The procedural memory is stored in the ``users`` table as
    a text blob; ``user_background`` captures long-term context.

    Args:
        user: Authenticated user payload (JWT).

    Returns:
        JSON with discord_id, discord_name, procedural_memory, and
        user_background fields.
    """
    user_id: str = user["sub"]

    if not _PROCEDURAL_DB.exists():
        return JSONResponse({
            "user_id": user_id,
            "procedural_memory": None,
            "user_background": None,
            "display_names": [],
        })

    try:
        async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT discord_name, display_names, procedural_memory, user_background "
                "FROM users WHERE discord_id = ?",
                (user_id,),
            )
            row = await cursor.fetchone()
    except Exception as exc:
        log.error(f"Procedural memory read failed for {user_id}: {exc}")
        raise HTTPException(status_code=503, detail="Memory database temporarily unavailable")

    if row is None:
        return JSONResponse({
            "user_id": user_id,
            "procedural_memory": None,
            "user_background": None,
            "display_names": [],
        })

    display_names: list[str] = []
    try:
        display_names = json.loads(row["display_names"] or "[]")
    except (json.JSONDecodeError, TypeError):
        pass

    return JSONResponse({
        "user_id": user_id,
        "discord_name": row["discord_name"],
        "display_names": display_names,
        "procedural_memory": row["procedural_memory"],
        "user_background": row["user_background"],
    })


# ── Update Procedural Memory ─────────────────────────────────────────

@router.put("/memory/procedural")
async def update_procedural_memory(
    request: Request,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Update the authenticated user's procedural memory and background.

    Accepts PATCH semantics — only provided fields are updated.

    Args:
        request: FastAPI request containing JSON body with optional fields
            ``procedural_memory`` and ``user_background``.
        user: Authenticated user payload (JWT).

    Returns:
        JSON confirming the update with ``detail`` and ``user_id``.

    Raises:
        HTTPException: 400 if unknown fields, no valid fields or a too long text is provided.
        HTTPException: 404 if the memory database or user record is not found.
        HTTPException: 503 if the database operation fails.
    """
    body: dict = await read_json_limited(request)

    allowed = {"procedural_memory", "user_background"}
    unknown = set(body.keys()) - allowed
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown fields: {sorted(unknown)}")

    procedural_memory = body.get("procedural_memory")
    user_background = body.get("user_background")
    for field, value in (("procedural_memory", procedural_memory), ("user_background", user_background)):
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f"'{field}' must be text")

    if procedural_memory is None and user_background is None:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one of: procedural_memory, user_background",
        )

    user_id: str = user["sub"]

    if not _PROCEDURAL_DB.exists():
        raise HTTPException(status_code=404, detail="Memory database not found")

    async with user_memory_lock(user_id):
        try:
            async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
                cursor = await db.execute(
                    "SELECT discord_id FROM users WHERE discord_id = ?", (user_id,)
                )
                row = await cursor.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="User memory record not found")

                stored = await (await db.execute(
                    "SELECT procedural_memory, user_background FROM users WHERE discord_id = ?", (user_id,)
                )).fetchone()

                for name, text, old in (
                    ("procedural_memory", procedural_memory, stored[0]),
                    ("user_background", user_background, stored[1]),
                ):
                    # A text the bot itself wrote may be longer; it can still be edited, not extended.
                    limit = max(MAX_MEMORY_CHARS, len(old or ""))
                    if text is not None and len(text) > limit:
                        raise HTTPException(status_code=400, detail=f"'{name}' may be at most {limit} characters long")

                # [source: ...] tags say where a fact was told; a member cannot add one by hand.
                updates = []
                params = []
                if procedural_memory is not None:
                    updates.append("procedural_memory = ?")
                    params.append(drop_unknown_tags(procedural_memory, stored[0]))
                if user_background is not None:
                    updates.append("user_background = ?")
                    params.append(drop_unknown_tags(user_background, stored[1]))

                params.append(user_id)
                await db.execute(
                    f"UPDATE users SET {', '.join(updates)} WHERE discord_id = ?",
                    params,
                )
                await db.commit()
        except HTTPException:
            raise
        except Exception as exc:
            log.error(f"update_procedural_memory failed for {user_id}: {exc}")
            raise HTTPException(status_code=503, detail="Memory database temporarily unavailable")

        await forget_member(request.app.state.bot, user_id, erased=False)
    log.info(f"User {user_id} updated procedural memory")
    return JSONResponse({"detail": "Memory updated", "user_id": user_id})


# ── Episodic Memory ───────────────────────────────────────────────────

def _top_channels(row: aiosqlite.Row) -> dict[str, Any]:
    """Decode historical per-channel counts, omitting an invalid record's counts."""
    try:
        counts = json.loads(row["top_channels"] or "{}")
        if not isinstance(counts, dict):
            raise ValueError("Top channels must be a JSON object")
        return counts
    except (ValueError, TypeError):
        # The remaining statistics are independent of the damaged channel counts.
        log.error("Invalid historical top channel counts", exc_info=True)
        return {}


def _readable_channel_ids(guild: Any, user_id: str, counts: dict[str, Any]) -> dict[str, str]:
    """Resolve historical ID or name keys to currently readable channel IDs.

    Args:
        guild: Current Discord guild, if still available to the bot.
        user_id: Discord member ID.
        counts: Historical channel counts, keyed by IDs or legacy names.

    Returns:
        Mapping from each readable historical key to its resolved channel ID.
    """
    if guild is None:
        return {}
    member = guild.get_member(int(user_id))
    if member is None:
        return {}
    readable = {}
    for key in counts:
        if key.isdigit():
            channel = guild.get_channel_or_thread(int(key))
        else:
            matches = [channel for channel in guild.channels if channel.name == key]
            channel = matches[0] if len(matches) == 1 else None
        if can_read(channel, member):
            readable[key] = str(channel.id)
    return readable


@router.get("/memory/episodic")
async def get_episodic_memory(
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
    guild_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> JSONResponse:
    """Return paginated episodic memory entries for the authenticated user.

    Uses the ``user_stats`` table which records per-user per-guild
    activity metrics. Optionally filters by guild.

    Args:
        user: Authenticated user payload (JWT).
        guild_id: Optional guild filter.
        limit: Maximum records to return (max 100).
        offset: Pagination offset.

    Returns:
        JSON with episodic memory records and pagination info.
    """
    user_id: str = user["sub"]
    limit = max(1, min(limit, 100))
    offset = max(0, offset)

    if not _PROCEDURAL_DB.exists():
        return JSONResponse({"user_id": user_id, "records": [], "total": 0})

    try:
        async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
            db.row_factory = aiosqlite.Row

            if guild_id:
                cursor = await db.execute(
                    "SELECT guild_id, total_messages, active_hours, top_channels, "
                    "streak_days, last_active_at, first_message_at "
                    "FROM user_stats WHERE user_id = ? AND guild_id = ? LIMIT ? OFFSET ?",
                    (user_id, guild_id, limit, offset),
                )
                count_cursor = await db.execute(
                    "SELECT COUNT(*) FROM user_stats WHERE user_id = ? AND guild_id = ?",
                    (user_id, guild_id),
                )
            else:
                cursor = await db.execute(
                    "SELECT guild_id, total_messages, active_hours, top_channels, "
                    "streak_days, last_active_at, first_message_at "
                    "FROM user_stats WHERE user_id = ? ORDER BY total_messages DESC LIMIT ? OFFSET ?",
                    (user_id, limit, offset),
                )
                count_cursor = await db.execute(
                    "SELECT COUNT(*) FROM user_stats WHERE user_id = ?",
                    (user_id,),
                )

            rows = await cursor.fetchall()
            total = (await count_cursor.fetchone())[0]

    except Exception as exc:
        log.error(f"Episodic memory read failed for {user_id}: {exc}")
        raise HTTPException(status_code=503, detail="Memory database temporarily unavailable")

    # Enrichment: Fetch episodic memory summaries if episodic db exists
    bot = request.app.state.bot
    channel_summaries: dict[str, str] = {}
    all_target_channel_ids: set[str] = set()
    channel_counts = []
    for row in rows:
        counts = _top_channels(row)
        channel_counts.append(counts)
        guild = bot.get_guild(int(row["guild_id"]))
        all_target_channel_ids.update(_readable_channel_ids(guild, user_id, counts).values())

    if _EPISODIC_DB.exists() and all_target_channel_ids:
        try:
            async with aiosqlite.connect(str(_EPISODIC_DB)) as edb:
                edb.row_factory = aiosqlite.Row
                placeholders = ",".join(["?"] * len(all_target_channel_ids))
                m_cursor = await edb.execute(
                    f"SELECT channel_id, last_summary_text FROM channel_memory_state WHERE channel_id IN ({placeholders})",
                    list(all_target_channel_ids)
                )
                mrows = await m_cursor.fetchall()
                for mrow in mrows:
                    channel_summaries[str(mrow["channel_id"])] = mrow["last_summary_text"]
        except Exception:
            # The basic activity statistics remain available without summary enrichment.
            log.error("Failed to fetch episodic enrichment", exc_info=True)

    records = []
    for row, counts in zip(rows, channel_counts):
        gid = row["guild_id"]
        guild = bot.get_guild(int(gid))
        # Permissions can change while the database query is in progress.
        readable = _readable_channel_ids(guild, user_id, counts)
        mems = {key: channel_summaries[cid] for key, cid in readable.items() if cid in channel_summaries}
        guild_name = guild.name if guild else gid
        
        record: dict[str, Any] = {
            "guild_id": gid,
            "guild_name": guild_name,
            "total_messages": row["total_messages"],
            "streak_days": row["streak_days"],
            "last_active_at": row["last_active_at"],
            "first_message_at": row["first_message_at"],
            "channel_memories": mems
        }
        try:
            record["active_hours"] = json.loads(row["active_hours"] or "{}")
        except (json.JSONDecodeError, TypeError):
            record["active_hours"] = {}
        record["top_channels"] = {key: counts[key] for key in readable}
        records.append(record)

    return JSONResponse({
        "user_id": user_id,
        "records": records,
        "total": total,
        "limit": limit,
        "offset": offset,
    })


# ── Per-Guild Episodic Deletion ───────────────────────────────────────

@router.delete("/memory/episodic/{guild_id}")
async def delete_episodic_by_guild(
    guild_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> JSONResponse:
    """Delete the authenticated user's episodic memory for a specific guild.

    Removes only the member's stats rows for (user_id, guild_id): ``user_stats`` and
    ``user_public_terms``.
    Does not affect procedural memory or other guilds.

    Args:
        guild_id: Discord guild ID to delete episodic memory for.
        user: Authenticated user payload (JWT).

    Returns:
        JSON confirming deletion.
    """
    user_id: str = user["sub"]

    if not _PROCEDURAL_DB.exists():
        raise HTTPException(status_code=404, detail="Memory database not found")

    try:
        async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
            removed = await delete_member_stats(db, user_id, guild_id)
            await db.commit()
            deleted = sum(removed.values())
    except Exception as exc:
        log.error(f"delete_episodic_by_guild failed for {user_id}/{guild_id}: {exc}")
        raise HTTPException(status_code=503, detail="Memory database temporarily unavailable")

    if deleted == 0:
        raise HTTPException(status_code=404, detail="No episodic memory found for this guild")

    log.info(f"Deleted episodic memory for user {user_id} in guild {guild_id}")
    return JSONResponse({
        "detail": "Episodic memory deleted for guild",
        "user_id": user_id,
        "guild_id": guild_id,
        "deleted_rows": removed,
    })


# ── GDPR Delete ───────────────────────────────────────────────────────

@router.delete("/memory")
async def delete_user_memory(
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
) -> JSONResponse:
    """Delete all memory data for the authenticated user (GDPR right-to-erasure).

    Removes records from:
        - ``users`` table (procedural memory, background)
        - ``user_stats`` table (activity statistics)
        - Personal stats in the stats collector database

    This operation is irreversible. The request body must contain
    ``{"confirm": true}`` as a safety gate.

    Args:
        request: FastAPI request.
        user: Authenticated user payload (JWT).

    Returns:
        JSON with deletion confirmation and row counts.

    Raises:
        HTTPException: 400 if confirmation is missing.
        HTTPException: 503 if database operations fail.
    """
    body: dict[str, Any] = await read_json_limited(request)
    if not body.get("confirm"):
        raise HTTPException(
            status_code=400,
            detail="Deletion requires {'confirm': true} in request body",
        )

    user_id: str = user["sub"]
    deleted: dict[str, int] = {}

    async with user_memory_lock(user_id):
        # Delete from procedural memory DB
        if _PROCEDURAL_DB.exists():
            try:
                async with aiosqlite.connect(str(_PROCEDURAL_DB)) as db:
                    c = await db.execute("DELETE FROM users WHERE discord_id = ?", (user_id,))
                    deleted["procedural_users"] = c.rowcount
                    deleted.update(await delete_member_stats(db, user_id))
                    await db.commit()
            except Exception as exc:
                log.error(f"Failed to delete procedural memory for {user_id}: {exc}")
                raise HTTPException(
                    status_code=503, detail="Failed to delete memory data"
                )
            await forget_member(request.app.state.bot, user_id, erased=True)

    # Delete from stats DB
    stats_db = Path(ROOT_DIR) / "data" / "stats" / "stats.db"
    if stats_db.exists():
        try:
            async with aiosqlite.connect(str(stats_db)) as db:
                cursor = await db.execute(
                    "DELETE FROM message_events WHERE user_id = ?", (user_id,)
                )
                deleted["message_events"] = cursor.rowcount
                cursor = await db.execute(
                    "DELETE FROM command_events WHERE user_id = ?", (user_id,)
                )
                deleted["command_events"] = cursor.rowcount
                await db.commit()
        except Exception as exc:
            log.warning(f"Failed to delete stats data for {user_id}: {exc}")


    log.info(f"GDPR deletion completed for user {user_id}: {deleted}")
    return JSONResponse({
        "detail": "All personal memory data deleted",
        "user_id": user_id,
        "deleted_rows": deleted,
    })
