"""Erasing a member's cumulative stats from the procedural memory database."""

from __future__ import annotations

from typing import Optional

import aiosqlite

from cogs.memory.db.member_tables import MEMBER_STATS_TABLES, USER_STATS_TEXT_COLUMNS


async def delete_member_stats(
    db: aiosqlite.Connection, user_id: str, guild_id: Optional[str] = None
) -> dict[str, int]:
    """Deletes a member's stats rows (without committing).

    Args:
        db: Open connection to the procedural database.
        user_id: The member.
        guild_id: Only this guild (default: every guild).

    Returns:
        Deleted row counts by table. A table the database does not have yet counts as 0.
    """
    where, params = "user_id = ?", [user_id]
    if guild_id is not None:
        where, params = where + " AND guild_id = ?", params + [guild_id]
    deleted: dict[str, int] = {}
    for table in MEMBER_STATS_TABLES:
        try:
            cursor = await db.execute(f"DELETE FROM {table} WHERE {where}", params)
        except aiosqlite.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            deleted[table] = 0
        else:
            deleted[table] = cursor.rowcount
    return deleted


async def clear_member_terms(
    db: aiosqlite.Connection, user_id: str, guild_id: Optional[str] = None,
) -> dict[str, int]:
    """Clear member-specific text counts, preserving activity and guild aggregates.

    Args:
        db: Open procedural database connection.
        user_id: Member whose personal terms are cleared.
        guild_id: Restrict deletion to a guild when specified.

    Returns:
        Changed row counts by table.
    """
    where, params = "user_id = ?", [user_id]
    if guild_id is not None:
        where += " AND guild_id = ?"
        params.append(guild_id)
    # Older procedural databases may predate personal term columns.
    cursor = await db.execute("PRAGMA table_info(user_stats)")
    existing = {row[1] for row in await cursor.fetchall()}
    columns = [column for column in USER_STATS_TEXT_COLUMNS if column in existing]
    statements = {"user_public_terms": f"DELETE FROM user_public_terms WHERE {where}"}
    if columns:
        emptied = ", ".join(f"{column} = '{{}}'" for column in columns)
        changed = " OR ".join(f"{column} IS NOT '{{}}'" for column in columns)
        statements["user_stats"] = f"UPDATE user_stats SET {emptied} WHERE {where} AND ({changed})"
    deleted: dict[str, int] = {"user_stats": 0}
    for table, statement in statements.items():
        try:
            cursor = await db.execute(statement, params)
        except aiosqlite.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            deleted[table] = 0
        else:
            deleted[table] = cursor.rowcount
    return deleted
