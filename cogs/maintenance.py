"""Housekeeping: daily log compression/retention and the nightly database backup."""

import asyncio
from datetime import datetime
from pathlib import Path

from discord.ext import commands, tasks

from addons import settings
from addons.backup import BackupConfig, QdrantTarget, backed_up_on, create_backup
from addons.log_maintenance import run_log_maintenance
from addons.logging import get_logger
from addons.tokens import tokens
from function import func
from .community_lib.dates import configured_timezone

log = get_logger(server_id="Bot", source=__name__)


class MaintenanceCog(commands.Cog):
    """Runs the housekeeping jobs off the event loop."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # One attempt a day: a backup that fails (disk full) must not retry every half hour.
        self._backup_attempted = None

    async def cog_load(self) -> None:
        self.clean_logs.start()
        self.backup.start()

    async def cog_unload(self) -> None:
        self.clean_logs.cancel()
        self.backup.cancel()

    @tasks.loop(hours=24)
    async def clean_logs(self) -> None:
        try:
            config = getattr(settings.base_config, "logging", {}) or {}
            counts = await asyncio.to_thread(run_log_maintenance, config)
            if any(counts.values()):
                log.info(f"Log maintenance: {counts}")
        except Exception as e:
            await func.report_error(e, "cogs/maintenance.py/clean_logs")

    @clean_logs.before_loop
    async def _before_clean_logs(self) -> None:
        await self.bot.wait_until_ready()
        # Lets the startup log migration (cogs/stats_cog.py) go first.
        await asyncio.sleep(600)

    @tasks.loop(minutes=30)
    async def backup(self) -> None:
        try:
            config = BackupConfig.from_dict(getattr(settings.base_config, "backup", None))
            now = datetime.now(configured_timezone())
            if not config.enabled or now.hour < config.hour or self._backup_attempted == now.date():
                return
            self._backup_attempted = now.date()
            if backed_up_on(Path(config.dir), now):
                return
            memory = settings.memory_config
            target = None
            if (config.qdrant and getattr(memory, "enabled", False)
                    and getattr(memory, "vector_store_type", None) == "qdrant"):
                target = QdrantTarget(
                    url=memory.qdrant_url,
                    collection=memory.qdrant_collection_name,
                    api_key=getattr(tokens, "vector_store_api_key", None),
                )
            extra = [getattr(memory, "procedural_data_path", ""), getattr(memory, "episodic_data_path", "")]
            manifest = await asyncio.to_thread(create_backup, config, "data", extra, target, now)
            log.info(f"Backup {manifest['name']}: {len(manifest['databases'])} databases, qdrant={manifest['qdrant']}")
            if manifest["errors"]:
                raise OSError(f"Backup {manifest['name']} is incomplete: {manifest['errors']}")
        except Exception as e:
            await func.report_error(e, "cogs/maintenance.py/backup")

    @backup.before_loop
    async def _before_backup(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MaintenanceCog(bot))
