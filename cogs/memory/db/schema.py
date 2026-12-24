"""Database schema creation for the memory cog.

Contains SQL statements to create required tables and indexes, and performs
small migrations if needed.

All comments and logs are written in English per project rules.
"""
import sqlite3
from typing import Any
from addons.logging import get_logger
logger = get_logger(server_id="system", source=__name__)


def create_tables(conn: sqlite3.Connection) -> None:
    """Create necessary tables and indexes on the provided SQLite connection.

    This mirrors the previous implementation in DatabaseManager._create_tables.
    """
    cursor = conn.cursor()
    # Table for storing user information
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            discord_id TEXT PRIMARY KEY,
            discord_name TEXT,
            display_names TEXT, -- JSON array of nicknames
            procedural_memory TEXT,
            user_background TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    # Table for storing user profiles (e.g., custom system prompts)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS user_profiles (
            user_id TEXT PRIMARY KEY,
            profile_data TEXT,
            updated_at REAL NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (discord_id) ON DELETE CASCADE
        )
        """
    )

    # Table for system configuration
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )

    # Table for Guild and Channel Knowledge (Internal Memes, Relationships, etc.)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge (
            target_type TEXT, -- 'guild' or 'channel'
            target_id TEXT,
            content TEXT, -- Stored as a structured text block managed by AI Merge
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (target_type, target_id)
        );
        """
    )
    # Table for cumulative user statistics (per user × per guild)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS user_stats (
            user_id TEXT NOT NULL,
            guild_id TEXT NOT NULL,
            total_messages INTEGER NOT NULL DEFAULT 0,
            active_hours TEXT NOT NULL DEFAULT '{}',
            top_channels TEXT NOT NULL DEFAULT '{}',
            top_emojis TEXT NOT NULL DEFAULT '{}',
            top_words TEXT NOT NULL DEFAULT '{}',
            streak_days INTEGER NOT NULL DEFAULT 0,
            streak_last_date TEXT,
            last_active_at DATETIME,
            first_message_at DATETIME,
            PRIMARY KEY (user_id, guild_id)
        );
        """
    )

    # Per-channel word and emoji counts for each local week (Monday ``YYYY-MM-DD``),
    # since user_stats only keeps all-time totals. Kept per channel so that public
    # summaries can leave out channels not everyone can read.
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_weekly_terms (
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            week_start TEXT NOT NULL,
            kind TEXT NOT NULL, -- 'word' or 'emoji'
            term TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, week_start, kind, term, channel_id)
        );
        """
    )
    # The earlier per-guild table had no channel, so its counts could not be kept out of
    # public summaries; it only ever held a few days of data.
    cursor.execute("DROP TABLE IF EXISTS guild_weekly_terms")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_channel_weekly_terms_week ON channel_weekly_terms (week_start)")

    # Timestamped channel counts support arbitrary recap intervals, including midweek send times.
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_timed_terms (
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            kind TEXT NOT NULL,
            term TEXT NOT NULL,
            count INTEGER NOT NULL,
            PRIMARY KEY (guild_id, created_at, kind, channel_id, term)
        );
        """
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_channel_timed_terms_time ON channel_timed_terms (created_at)")

    # Each member's words and emojis, per channel, counted only for messages sent while the
    # channel was readable by everyone. user_stats.top_words cannot say that (it has no
    # channel and no history of permissions), so profiles and word clouds use this instead.
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS user_public_terms (
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            kind TEXT NOT NULL, -- 'word' or 'emoji'
            term TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, kind, term, channel_id)
        );
        """
    )
    # Writes look up one (member, channel, kind) scope and its least used term.
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_public_terms_scope "
        "ON user_public_terms (guild_id, user_id, channel_id, kind, count)"
    )

    # Net reaction count per message, for "most reacted message" style rankings
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS message_reactions (
            message_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            author_id TEXT NOT NULL,
            created_at REAL NOT NULL, -- UNIX time the message was sent
            count INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_reactions_guild_time "
        "ON message_reactions (guild_id, created_at)"
    )

    # Table for tracking historical log migration progress
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS log_migration_state (
            guild_id TEXT PRIMARY KEY,
            last_processed_date TEXT NOT NULL
        );
        """
    )

    # Table for tracking seen bot versions per guild (independent of memory cog state)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS guild_version_seen (
            guild_id     TEXT PRIMARY KEY,
            seen_version TEXT NOT NULL,
            seen_at      REAL NOT NULL
        );
        """
    )

    logger.info("Database tables created or verified successfully.")