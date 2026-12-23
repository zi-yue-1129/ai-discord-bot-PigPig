import asyncio
import contextlib
import os
import time
import discord
from discord.ext import commands
from discord import app_commands
from addons.logging import get_logger
log = get_logger(source=__name__, server_id="system")
logger = log
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from addons.settings import music_config
from .music_lib.youtube import YouTubeManager
from .music_lib.audio_manager import AudioManager
from .music_lib.state_manager import StateManager
from .music_lib.queue_manager import QueueManager, PlayMode
from .music_lib.context import PlaybackContext, user_shares_voice_channel
from .music_lib.prefetch import Prefetcher
from .music_lib.recommender import TasteMemory
from .music_lib.taste_store import TasteStore
from .music_lib.music_store import MusicStore
from .music_lib.filters import filter_chain, get_preset
from .music_lib.lyrics import LyricsClient, synced_excerpt
from .music_lib import session_store
from .music_lib.playlists import PlaylistService
from .music_lib.requests import RequestChannel
from .music_lib.service import FAILED_PLAY_DISCONNECT_SECONDS, HISTORY_SIZE, MusicService, classify_query
from .music_lib.ui_manager import UIManager
from .music_lib.ui.controls import remove_queue_field, set_queue_field
from .music_lib.ui.text import format_clock, shorten
from .music_lib.ui.song_select import SongSelectView
from cogs.language_manager import LanguageManager # Import LanguageManager
from function import func

# Playback attempts that may fail back-to-back before the player gives up.
MAX_CONSECUTIVE_FAILURES = 3
# How long a paused player may sit idle before the bot leaves the voice channel.
PAUSED_DISCONNECT_SECONDS = 300
# How long the bot waits in a voice channel nobody is in before it leaves and removes the panel.
EMPTY_CHANNEL_DISCONNECT_SECONDS = 60
# How long the player loop waits for the bot to be back in voice once discord.py dropped the connection.
VOICE_RECONNECT_GRACE_SECONDS = 15
# Give discord.py time for a slow retry, while bounding a stale voice client.
VOICE_RECONNECT_TIMEOUT_SECONDS = 120
# How long the "queue finished" message stays before the bot leaves the voice channel.
QUEUE_END_DISCONNECT_SECONDS = 10
# How often the players are saved, so a restart can pick them up again.
SESSION_SAVE_SECONDS = 10
# A saved player older than this is not resumed: the listeners have moved on.
SESSION_RESTORE_MAX_AGE_SECONDS = 1800

# Columns a song title may take in the queue list (full-width characters count twice), so a
# line with its length and requester still fits on one row of the player interface.
QUEUE_TITLE_WIDTH = 36
# Discord allows 25 options per menu and 100 characters per option label.
QUEUE_MENU_LIMIT = 25
QUEUE_MENU_LABEL_WIDTH = 90
# A stage topic may hold 120 characters (counted here as columns, which is stricter).
STAGE_TOPIC_WIDTH = 110


class PlaybackAbortedError(RuntimeError):
    """Raised when consecutive failures exhausted the retry budget."""


class YTMusic(commands.Cog):
    # Read by llm.self_knowledge so the bot can explain the player when asked.
    GUIDE_NOTES = (
        "The player message has buttons: ⏮️ previous, ⏯️ pause or resume, ⏭️ skip, ⏹️ stop, 🔄 loop mode, "
        "🔀 shuffle, 📜 show or hide the queue list, 🎶 autoplay (keeps adding recommended songs). "
        "With the queue list shown, two menus under it play a queued song next or remove one. "
        "Members must be in the bot's voice channel to control it. /play takes YouTube links or keywords, "
        "SoundCloud links and Spotify track links; with insert it plays next. "
        "In chat the bot can also play, skip, pause, queue and change the volume when asked."
    )

    def __init__(self, bot):
        self.bot = bot
        self.youtube = None  # Will be initialized in setup_hook
        self._executor = ThreadPoolExecutor(max_workers=3)
        self.settings = music_config
        
        # Initialize managers
        self.audio_manager = AudioManager()
        self.state_manager = bot.state_manager
        self.queue_manager = QueueManager(bot=bot)
        self.ui_manager = bot.ui_manager
        self.lang_manager: Optional[LanguageManager] = None # Initialize lang_manager
        self.disconnect_timers = {}
        # Background tasks that delete a finished song's file once its download completes.
        self._cleanup_tasks: set = set()
        # Only one song change at a time per guild (two requests must not both start one).
        self._play_locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Joining and leaving a voice channel never overlap.
        self._session_locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._autoplay_locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Requests being looked up right now: the idle timer must not leave under them.
        self._pending_requests: Counter = Counter()
        # Bumped whenever a guild's session is torn down, so slow work started before is dropped.
        self._session_ids: Counter = Counter()
        self._background_tasks: set = set()
        # Monotonic clock used to measure how long a song has really played (replaced in tests).
        self._clock = time.monotonic
        # What each guild plays, requests and skips; guides autoplay recommendations.
        self._taste_store = TasteStore(music_config.autoplay.database_path)
        self._taste: Dict[int, TasteMemory] = {}
        # Each guild's music settings (DJ role, 24/7, ...) and the saved playlists.
        library = music_config.library
        self.store = MusicStore(
            library.database_path, max_playlists=library.max_playlists, max_tracks=library.max_playlist_tracks
        )
        self.service = MusicService(self, music_config.ai, music_config.streaming)
        self.lyrics = LyricsClient(music_config.lyrics)
        self.sessions = session_store.SessionStore(Path(library.database_path).with_name("sessions.db"))
        self._saved_sessions: set = set()
        self._session_saver: Optional[asyncio.Task] = None
        self._sessions_restored = False
        self.playlists = PlaylistService(self)
        self.requests = RequestChannel(self)
        self.prefetcher = Prefetcher(
            get_youtube=lambda: self.youtube,
            queue_manager=self.queue_manager,
            get_folder=lambda guild_id: self._get_guild_folder(guild_id)[1],
        )

    def taste_for(self, guild_id: int) -> TasteMemory:
        """Returns the taste memory of a guild, creating it on first use."""
        if guild_id not in self._taste:
            self._taste[guild_id] = TasteMemory(
                history_size=music_config.autoplay.history_size, store=self._taste_store, guild_id=guild_id
            )
        return self._taste[guild_id]

    async def setup_hook(self):
        """Initialize async components and LanguageManager."""
        self.youtube = await YouTubeManager.create()
        # Attempt early load; each command also lazy-loads if this returns None.
        self.lang_manager = self.bot.get_cog("LanguageManager")

    @app_commands.command(name="mode", description="Set the play mode (no loop / loop queue / loop one song)")
    @app_commands.choices(mode=[
        app_commands.Choice(name="No loop", value="no_loop"),
        app_commands.Choice(name="Loop queue", value="loop_queue"),
        app_commands.Choice(name="Loop one song", value="loop_single")
    ])
    async def mode(self, interaction: discord.Interaction, mode: app_commands.Choice[str]):
        """播放模式命令"""
        guild_id = interaction.guild.id
        if not await self._ensure_can_control(interaction):
            return
        if not self.lang_manager: # Ensure lang_manager is loaded
             self.lang_manager = self.bot.get_cog("LanguageManager")
             if not self.lang_manager:
                 await interaction.response.send_message("Language manager not loaded.", ephemeral=True)
                 return
 
         # Localize choices (name is already localized by decorator, but value needs translation for response)
        mode_value = mode.value
        mode_name = self.lang_manager.translate(str(guild_id), "commands", "mode", "choices", mode_value)

        self.queue_manager.set_play_mode(guild_id, PlayMode(mode_value))

        title = self.lang_manager.translate(str(guild_id), "commands", "mode", "responses", "success", mode=mode_name)
        embed = discord.Embed(title=f"✅ | {title}", color=discord.Color.blue())
        await interaction.response.send_message(embed=embed)
        message = await interaction.original_response()
        state = self.state_manager.get_state(interaction.guild.id)
        state.ui_messages.append(message)
        await self._refresh_player_buttons(guild_id)

    @app_commands.command(name="shuffle", description="Toggle shuffle")
    async def shuffle(self, interaction: discord.Interaction):
        """隨機播放命令"""
        guild_id = interaction.guild.id
        if not await self._ensure_can_control(interaction):
            return
        if not self.lang_manager: # Ensure lang_manager is loaded
             self.lang_manager = self.bot.get_cog("LanguageManager")
             if not self.lang_manager:
                 await interaction.response.send_message("Language manager not loaded.", ephemeral=True)
                 return
 
        is_shuffle = self.queue_manager.toggle_shuffle(guild_id)
        status_key = "enabled" if is_shuffle else "disabled"
        status = self.lang_manager.translate(str(guild_id), "commands", "shuffle", "responses", status_key)
        title = self.lang_manager.translate(str(guild_id), "commands", "shuffle", "responses", "success", status=status)
        embed = discord.Embed(title=f"✅ | {title}", color=discord.Color.blue())
        await interaction.response.send_message(embed=embed)
        message = await interaction.original_response()
        state = self.state_manager.get_state(interaction.guild.id)
        state.ui_messages.append(message)
        await self._refresh_player_buttons(guild_id)

    async def _refresh_player_buttons(self, guild_id: int) -> None:
        """Redraws the control buttons so the loop and shuffle states match the settings."""
        view = self.ui_manager.get_current_view(guild_id)
        if view:
            await view.update_button_state()

    async def _reply_service_result(self, interaction: discord.Interaction, result: Any, success_key: str, **format_args: Any) -> None:
        """Answer a slash command from a service result.

        Args:
            interaction: The command interaction (not answered yet).
            result: The ``ActionResult`` returned by the service.
            success_key: Translation key under ``commands.<name>.responses`` is chosen by the caller.
            **format_args: Values substituted into the success message.
        """
        guild_id = str(interaction.guild.id)
        if result.ok:
            title = self.lang_manager.translate(guild_id, "commands", *success_key.split("."), **format_args)
            embed = discord.Embed(title=f"✅ | {title}", color=discord.Color.blue())
            await interaction.response.send_message(embed=embed)
            return
        if result.reason == "not_in_bot_channel":
            text = self.lang_manager.translate(guild_id, "system", "music", "controls", "not_in_channel")
        else:
            text = self.lang_manager.translate(guild_id, "system", "music", "ai_errors", result.reason, detail=result.detail)
        await interaction.response.send_message(embed=discord.Embed(title=f"❌ | {text}", color=discord.Color.red()), ephemeral=True)

    @app_commands.command(name="volume", description="Set the music volume (0-100)")
    @app_commands.describe(percent="Volume percent (0-100)")
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
        """音量命令"""
        if not self.lang_manager:
            self.lang_manager = self.bot.get_cog("LanguageManager")
        result = await self.service.set_volume(PlaybackContext.from_interaction(interaction), percent)
        await self._reply_service_result(interaction, result, "volume.responses.success", percent=percent)

    @app_commands.command(name="queue_remove", description="Remove a song from the queue")
    @app_commands.describe(position="The song's place in the queue (1 is next)")
    async def queue_remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, 50]):
        """移除待播歌曲命令"""
        if not self.lang_manager:
            self.lang_manager = self.bot.get_cog("LanguageManager")
        result = await self.service.remove_from_queue(PlaybackContext.from_interaction(interaction), position)
        title = result.data.get("title", "") if result.ok else ""
        await self._reply_service_result(interaction, result, "queue_tools.responses.removed", title=title, position=position)

    @app_commands.command(name="queue_clear", description="Clear the queue (the current song keeps playing)")
    async def queue_clear(self, interaction: discord.Interaction):
        """清空待播清單命令"""
        if not self.lang_manager:
            self.lang_manager = self.bot.get_cog("LanguageManager")
        result = await self.service.clear_queue(PlaybackContext.from_interaction(interaction))
        count = result.data.get("removed", 0) if result.ok else 0
        await self._reply_service_result(interaction, result, "queue_tools.responses.cleared", count=count)

    @app_commands.command(name="play", description="Play a video by link or keywords, or refresh the player")
    @app_commands.describe(query="Video link or keywords (leave empty to refresh the player)", insert="Play it next, ahead of the queue")
    async def play(self, interaction: discord.Interaction, query: Optional[str] = None, insert: bool = False) -> None:
        """Plays a requested song or refreshes the player panel."""
        guild_id = interaction.guild.id
        if not self.lang_manager: # Ensure lang_manager is loaded
            self.lang_manager = self.bot.get_cog("LanguageManager")
            if not self.lang_manager:
                await interaction.response.send_message("Language manager not loaded.", ephemeral=True)
                return

        # 檢查使用者是否已在語音頻道
        if not interaction.user.voice:
            title = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "no_voice_channel")
            embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # While music is playing (or paused) only people in the bot's channel may use /play.
        current_client = interaction.guild.voice_client
        if (current_client is not None
                and (self._is_busy(guild_id, current_client) or self._pending_requests[guild_id])
                and not user_shares_voice_channel(interaction.user, current_client)):
            await interaction.response.send_message(
                self.lang_manager.translate(str(guild_id), "system", "music", "controls", "not_in_channel"),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        if query:
            async with self.serving_request(interaction.guild):
                await self._connect_and_play(interaction, query, insert)
        else:
            await self._connect_and_play(interaction, query, insert)

    async def _connect_and_play(self, interaction: discord.Interaction, query: Optional[str], insert: bool) -> None:
        """Joins the requester's channel and serves a deferred ``/play``."""
        guild_id = interaction.guild.id
        # 連接至語音頻道
        channel = interaction.user.voice.channel
        if interaction.guild.voice_client is None:
            try:
                await self.connect_voice(interaction.guild, channel)
            except Exception as e:
                await func.report_error(e, "music.py/play/channel.connect")
                title = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "voice_connect_failed")
                embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
                await interaction.edit_original_response(embed=embed)
                return
        if interaction.guild.voice_client is None or interaction.guild.voice_client.channel != channel:
            # The bot is idle in another channel (busy was refused above): follow the requester,
            # unless a song started there meanwhile.
            failure = await self.service._ensure_voice(PlaybackContext.from_interaction(interaction))
            if failure:
                await self._edit_with_failure(interaction, failure)
                return

        # 如果沒有提供查詢，刷新UI
        if not query:
            state = self.state_manager.get_state(guild_id)
            voice_client = interaction.guild.voice_client
            
            is_active = not self.queue_manager.get_queue(guild_id).empty() or (voice_client and voice_client.is_playing())

            if is_active:
                await self.ui_manager.update_player_ui(
                    interaction,
                    state.current_song,
                    state.current_message,
                    self.youtube,
                    self
                )
                refresh_message = self.lang_manager.translate(str(guild_id), "commands", "play", "responses", "refreshed_ui")
                await interaction.edit_original_response(content=refresh_message)
            else:
                no_song_message = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "nothing_playing")
                await interaction.edit_original_response(content=no_song_message)
            return

        # 如果有提供查詢，將音樂加入播放清單
        logger.info(f"[音樂] 伺服器 ID： {interaction.guild.name}, 使用者名稱： {interaction.user.name}, 使用者輸入： {query}")
        
        session = self._session_ids[guild_id]
        query, problem = await self.service.resolve_query(query)
        stopped = self.service._left_meanwhile(guild_id, session)
        if stopped:
            await self._edit_with_failure(interaction, stopped)
            return
        if problem:
            title = self.lang_manager.translate(str(interaction.guild.id), "commands", "play", "errors", "spotify_failed")
            embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
            await interaction.edit_original_response(embed=embed)
            return

        query_kind = classify_query(query)
        if query_kind == "playlist":
            await self._handle_playlist(interaction, query.strip())
        elif query_kind == "video":
            is_valid = await self._handle_single_video(interaction, query.strip(), play_next=insert)
            if not is_valid:
                return
        else:
            await self._handle_search(interaction, query, play_next=insert)
            return
        
        # 播放音樂
        voice_client = interaction.guild.voice_client
        if voice_client and self._is_idle(voice_client):
            await self.play_next(interaction)

    async def _edit_with_failure(self, interaction: discord.Interaction, failure: Any) -> None:
        """Shows on a deferred ``/play`` why the service refused it."""
        guild_id = str(interaction.guild.id)
        if failure.reason == "not_in_bot_channel":
            text = self.lang_manager.translate(guild_id, "system", "music", "controls", "not_in_channel")
        else:
            text = self.lang_manager.translate(guild_id, "system", "music", "ai_errors", failure.reason, detail=failure.detail)
        await interaction.edit_original_response(embed=discord.Embed(title=f"❌ | {text}", color=discord.Color.red()))

    async def _handle_playlist(self, interaction: discord.Interaction, url: str):
        """Handle playlist URL"""
        guild_id = interaction.guild.id
        ctx = PlaybackContext.from_interaction(interaction)
        added_songs, total, failure = await self.service.enqueue_playlist(ctx, url)

        if failure and failure.reason != "lookup_failed":
            await self._edit_with_failure(interaction, failure)
            return
        if failure:
            title = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "playlist_download_failed", error=failure.detail)
            embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
            await interaction.edit_original_response(embed=embed)
            return

        description = "\n".join([f"🎵 {info['title']}" for info in added_songs])
        title = self.lang_manager.translate(str(guild_id), "commands", "play", "responses", "playlist_added", count=len(added_songs), total=total)
        embed = discord.Embed(
            title=f"✅ | {title}",
            description=description,
            color=discord.Color.blue()
        )
        await interaction.edit_original_response(embed=embed)

    async def _handle_single_video(self, interaction: discord.Interaction, url: str, play_next: bool = False) -> bool:
        """Handle single video URL"""
        guild_id_str = str(interaction.guild.id)
        video_info, failure = await self.service.enqueue_video(
            PlaybackContext.from_interaction(interaction), url, play_next
        )

        if failure and failure.reason == "queue_full":
            title = self.lang_manager.translate(guild_id_str, "commands", "play", "errors", "queue_full_title")
            desc = self.lang_manager.translate(guild_id_str, "commands", "play", "errors", "queue_full_desc")
            embed = discord.Embed(title=f"❌ | {title}", description=desc, color=discord.Color.red())
            await interaction.edit_original_response(embed=embed)
            return False
        if failure and failure.reason != "lookup_failed":
            await self._edit_with_failure(interaction, failure)
            return False
        if failure:
            title = self.lang_manager.translate(guild_id_str, "commands", "play", "errors", "video_info_failed", error=failure.detail)
            embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
            await interaction.edit_original_response(embed=embed)
            return False

        title = self.lang_manager.translate(guild_id_str, "commands", "play", "responses", "song_added", title=video_info['title'])
        embed = discord.Embed(title=f"✅ | {title}", color=discord.Color.blue())
        await interaction.edit_original_response(embed=embed)
        return True

    async def _handle_search(self, interaction: discord.Interaction, query: str, play_next: bool = False) -> None:
        """Searches for tracks and offers a selection while the session is current."""
        guild_id = interaction.guild.id
        session = self._session_ids[guild_id]
        results = await self.youtube.search_videos(query)
        stopped = self.service._left_meanwhile(guild_id, session)
        if stopped:
            await self._edit_with_failure(interaction, stopped)
            return
        if not results:
            title = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "no_results")
            embed = discord.Embed(title=f"❌ | {title}", color=discord.Color.red())
            await interaction.edit_original_response(embed=embed)
            return
        
        # Format durations properly
        formatted_results = []
        for i, result in enumerate(results, 1):
            duration_secs = result.get('duration') or 0
            minutes, seconds = divmod(duration_secs, 60)
            duration_str = f"{int(minutes):02d}:{int(seconds):02d}"
            formatted_results.append(f"{i}. {result['title']} ({duration_str})")

        view = SongSelectView(self, results, interaction, play_next)
        desc_prefix = self.lang_manager.translate(str(guild_id), "commands", "play", "responses", "select_song")
        description = f"{desc_prefix}\n\n" + "\n".join(formatted_results)
        embed_title = self.lang_manager.translate(str(guild_id), "commands", "play", "responses", "search_results_title")
        embed = discord.Embed(
            title=f"🔍 | {embed_title}",
            description=description,
            color=discord.Color.blue()
        )
        
        await interaction.edit_original_response(embed=embed, view=view)
        # Stay while the listener is choosing from the menu.
        voice_client = interaction.guild.voice_client
        if voice_client and self._is_idle(voice_client) and self.queue_manager.is_queue_empty(guild_id):
            await self._start_disconnect_timer(guild_id, view.timeout)

    async def connect_voice(self, guild: Any, channel: Any) -> None:
        """Joins ``channel`` unless the bot is already connected in the guild."""
        async with self._session_locks[guild.id]:
            if guild.voice_client is None:
                await channel.connect()

    @contextlib.asynccontextmanager
    async def serving_request(self, guild: Any):
        """Keeps the bot in the voice channel while a song request is being served.

        Looking a song up can take longer than the queue-end timer, which would leave
        the channel under the requester.
        """
        guild_id = guild.id
        # Wait for a disconnect that is already under way.
        async with self._session_locks[guild_id]:
            self._pending_requests[guild_id] += 1
            voice_client = guild.voice_client
            if voice_client is not None and not voice_client.is_paused():
                await self._cancel_disconnect_timer(guild_id)
        try:
            yield
        finally:
            self._pending_requests[guild_id] -= 1
            if not self._pending_requests[guild_id]:
                await self._leave_if_nothing_to_play(guild)

    async def _leave_if_nothing_to_play(self, guild: Any) -> None:
        """Restarts the idle timer when a finished request left the player with nothing to do."""
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected() or not self._is_idle(voice_client):
            return
        if self.state_manager.get_state(guild.id).current_song or not self.queue_manager.is_queue_empty(guild.id):
            return
        timer = self.disconnect_timers.get(guild.id)
        if timer is None or timer.done():
            await self._start_disconnect_timer(guild.id, QUEUE_END_DISCONNECT_SECONDS)

    async def play_next(self, source: Any, force_new: bool = False) -> None:
        """Play the next song in the queue.

        Failures are retried with the following song, but only up to
        ``MAX_CONSECUTIVE_FAILURES`` times in a row; after that playback stops
        and the channel is told, instead of grinding through the whole queue.

        Args:
            source: A ``PlaybackContext`` or the ``discord.Interaction`` it is built from.
            force_new: Whether to force playing a new song instead of looping.
        """
        ctx = PlaybackContext.coerce(source)
        async with self._play_locks[ctx.guild.id]:
            await self._play_next_locked(ctx, force_new)

    def _playback_is_taken(self, guild_id: int, voice_client: Any) -> bool:
        """Tells whether a song is already on, or its player loop is about to move on."""
        if not self._is_idle(voice_client):
            return True
        state = self.state_manager.get_state(guild_id)
        task = state.player_loop_task
        # The song ended a moment ago: its own loop does the clean-up and starts the next one.
        return bool(state.current_song) and task is not None and not task.done() and task is not asyncio.current_task()

    def _is_busy(self, guild_id: int, voice_client: Any) -> bool:
        """Tells whether the player is in use, also in the gap between two songs.

        While it is, only people in the bot's channel may request songs or call it over.
        """
        return (
            self._playback_is_taken(guild_id, voice_client)
            or self._play_locks[guild_id].locked()
            or self.state_manager.get_state(guild_id).preparing is not None
            or not self.queue_manager.is_queue_empty(guild_id)
            or self.queue_manager.has_playlist_songs(guild_id)
            or bool(self.queue_manager.guild_finished.get(guild_id))
        )

    async def _play_next_locked(self, ctx: PlaybackContext, force_new: bool = False) -> None:
        """``play_next`` for a caller that already holds the guild's play lock."""
        guild_id = ctx.guild.id
        voice_client = ctx.guild.voice_client

        if not voice_client or not voice_client.is_connected():
            return
        if self._playback_is_taken(guild_id, voice_client):
            return
        session = self._session_ids[guild_id]

        state = self.state_manager.get_state(guild_id)
        play_mode = self.queue_manager.get_play_mode(guild_id)

        try:
            if not force_new and play_mode == PlayMode.LOOP_SINGLE and state.current_song:
                await self._handle_single_loop(ctx, state, voice_client)
                return

            next_song = await self._get_next_song(ctx, guild_id, force_new)
            if session != self._session_ids[guild_id]:
                return  # stopped or disconnected while the song was being prepared
            if not next_song:
                await self._announce_queue_finished(ctx)
                return

            self.state_manager.update_state(guild_id, current_song=next_song)
            await self._play_song(ctx, next_song, voice_client)

        except PlaybackAbortedError:
            await self._abort_playback(ctx)
        except discord.errors.Forbidden:
            logger.error(f"[Music] Guild ID: {guild_id} - Forbidden error encountered. Stopping playback attempts to prevent infinite loop.")
            state.consecutive_failures = 0
        except Exception as e:
            await func.report_error(e, f"playing next song in guild {guild_id}")
            if session != self._session_ids[guild_id]:
                return
            state.consecutive_failures += 1
            if state.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                await self._abort_playback(ctx)
                return
            await self._play_next_locked(ctx, force_new=True)
        finally:
            state.preparing = None

    async def _send_channel_message(self, ctx: PlaybackContext, **kwargs: Any) -> Optional[discord.Message]:
        """Send a message to the player channel and track it for later cleanup.

        Args:
            ctx: The playback context holding the target channel.
            **kwargs: Arguments forwarded to ``channel.send``.

        Returns:
            The sent message, or ``None`` when it could not be delivered.
        """
        if ctx.channel is None:
            return None
        guild_id = ctx.guild.id
        try:
            message = await ctx.channel.send(**kwargs)
        except discord.errors.Forbidden:
            logger.warning(f"[Music] Guild ID: {guild_id} - Failed to send a channel message due to Forbidden (Missing Access).")
            return None
        except discord.HTTPException as send_err:
            logger.error(f"[Music] Guild ID: {guild_id} - Failed to send a channel message: {send_err}")
            return None
        self.state_manager.get_state(guild_id).ui_messages.append(message)
        return message

    async def _announce_queue_finished(self, ctx: PlaybackContext) -> None:
        """Tell the channel that the queue ran out and clear the current song."""
        guild_id = ctx.guild.id
        staying = self.store.get_settings(guild_id).stay_247
        title = self.lang_manager.translate(
            str(guild_id), "commands", "play", "responses", "queue_finished_staying" if staying else "queue_finished"
        )
        embed = discord.Embed(title=f"🌟 | {title}", color=discord.Color.blue())
        await self._send_channel_message(ctx, embed=embed)
        self.state_manager.update_state(guild_id, current_song=None, current_message=None, consecutive_failures=0)
        # The announcement promises a disconnect: keep it for a moment so it can be read, then
        # leave the channel and remove the messages. A new song cancels the timer.
        await self._start_disconnect_timer(guild_id, QUEUE_END_DISCONNECT_SECONDS)

    async def _abort_playback(self, ctx: PlaybackContext) -> None:
        """Give up after repeated failures: stop the player and tell the channel."""
        guild_id = ctx.guild.id
        logger.error(f"[Music] Guild ID: {guild_id} - Giving up after {MAX_CONSECUTIVE_FAILURES} consecutive playback failures.")
        voice_client = ctx.guild.voice_client
        if voice_client and voice_client.is_connected() and voice_client.is_playing():
            voice_client.stop()
        self.state_manager.cancel_player_loop(guild_id)
        self.state_manager.update_state(guild_id, current_song=None, consecutive_failures=0)

        title = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "playback_failed_title")
        desc = self.lang_manager.translate(str(guild_id), "commands", "play", "errors", "playback_failed_desc")
        embed = discord.Embed(title=f"❌ | {title}", description=desc, color=discord.Color.red())
        await self._send_channel_message(ctx, embed=embed)
        # Nothing plays any more: leave after a while unless someone requests a song.
        voice_client = ctx.guild.voice_client
        if voice_client and voice_client.is_connected() and self._is_idle(voice_client):
            await self._start_disconnect_timer(guild_id, FAILED_PLAY_DISCONNECT_SECONDS)

    async def _handle_single_loop(self, ctx: PlaybackContext, state: Any, voice_client: Any) -> None:
        """Handle single song loop playback"""
        try:
            if voice_client.is_playing():
                self.mark_user_stop(ctx.guild.id)
                voice_client.stop()

            song = state.current_song

            session = self._session_ids[ctx.guild.id]
            message = await self._post_player(ctx, state.current_song)
            if session != self._session_ids[ctx.guild.id]:
                await self._remove_orphan_player(ctx.guild.id, message)
                return
            audio_source = self._make_source(ctx.guild.id, song)
            self.state_manager.update_state(ctx.guild.id, current_message=message)

            voice_client.play(audio_source)
            # Each repeat is a play of its own in the history.
            self._record_play_event(ctx.guild.id, song, ctx, voice_client)
            self.state_manager.update_state(
                ctx.guild.id, user_stopped=False, force_next=False, position=0.0, skip_votes=set(), playback_ctx=ctx,
                song_started_at=self._clock(),
            )
            self.state_manager.cancel_player_loop(ctx.guild.id)
            task = self.bot.loop.create_task(self._player_loop(ctx, song))
            self.state_manager.update_state(ctx.guild.id, player_loop_task=task)
        except Exception as e:
            await func.report_error(e, "handling single loop")
            state.consecutive_failures += 1
            if state.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                await self._abort_playback(ctx)
                return
            await self._play_next_locked(ctx, force_new=True)

    async def _get_next_song(self, ctx: PlaybackContext, guild_id: int, force_new: bool) -> Optional[dict]:
        """Get the next playable song, skipping songs whose download fails.

        Raises:
            PlaybackAbortedError: If too many downloads failed back-to-back.
        """
        state = self.state_manager.get_state(guild_id)
        session = self._session_ids[guild_id]

        while True:
            # --- Autoplay Logic: Fill queue if empty ---
            if state.autoplay and self.queue_manager.is_queue_empty(guild_id):
                await self._trigger_autoplay(ctx, guild_id)
            if session != self._session_ids[guild_id]:
                return None

            # --- Queue Logic: Get next song ---
            next_song = await self.queue_manager.get_next_item(guild_id)

            # --- Loop Logic ---
            if not next_song and self.queue_manager.get_play_mode(guild_id) == PlayMode.LOOP_QUEUE:
                self.queue_manager.restart_cycle(guild_id)
                next_song = await self.queue_manager.get_next_item(guild_id)

            if not next_song:
                state.preparing = None
                return None
            # It is in no list until it plays: a restart in the meantime must still find it.
            state.preparing = next_song
            state.playback_ctx = ctx

            if next_song.get('is_live') and next_song.get('stream_url'):
                return next_song
            file_path = next_song.get('file_path')
            if file_path and await asyncio.to_thread(os.path.exists, file_path):
                return next_song
            if file_path:
                # The file is gone (an earlier copy of the same song deleted it): fetch it again.
                next_song['file_path'] = None
                next_song['stream_url'] = None
            elif next_song.get('stream_url'):
                return next_song

            # --- Download Logic: Ensure song is downloaded before playing ---
            _, folder = self._get_guild_folder(guild_id)
            potential_path = os.path.join(folder, f"{next_song.get('video_id')}.mp3")
            # While a download runs, the file may be there but only half converted.
            if (potential_path not in getattr(self.youtube, "downloads", ())
                    and os.path.isfile(potential_path)):
                logger.info(f"歌曲 '{next_song['title']}' 已存在於本地，更新檔案路徑。")
                next_song['file_path'] = potential_path
                return next_song

            logger.info(f"歌曲 '{next_song['title']}' 未下載，開始下載（或等待預先下載完成）...")
            _, error = await self.prefetcher.ensure_downloaded(ctx, next_song)
            if session != self._session_ids[guild_id]:
                return None
            if not error:
                return next_song

            logger.error(f"下載失敗: {next_song['title']} - {error}")
            state.consecutive_failures += 1
            if state.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                raise PlaybackAbortedError(f"{state.consecutive_failures} consecutive download failures")

    def _record_play_event(self, guild_id: int, song: dict, ctx: Any = None, voice_client: Any = None) -> None:
        """Logs one play of ``song`` for the play history (charts and recaps count every play).

        The player's text channel and the voice channel are kept, so a chart can leave out songs
        played where not everyone could hear or see them.
        """
        if not song.get('video_id'):
            return
        added_by = song.get('added_by')
        autoplay = added_by == self.bot.user.id
        song['play_event_id'] = self._taste_store.add_play_event(
            guild_id,
            song['video_id'],
            song.get('title') or '',
            requester_id=added_by if isinstance(added_by, int) and not autoplay else None,
            autoplay=autoplay,
            text_channel_id=_channel_id(ctx),
            voice_channel_id=_channel_id(voice_client),
        )

    async def _play_song(self, ctx: PlaybackContext, song: dict, voice_client: Any) -> None:
        """Play a song and update UI"""
        guild_id = ctx.guild.id
        session = self._session_ids[guild_id]
        await self._cancel_disconnect_timer(guild_id)
        if voice_client.is_playing():
            self.mark_user_stop(guild_id)
            voice_client.stop()

        # A file is preferred; otherwise the song plays from its stream and may need a resume.
        file_path = song.get('file_path')
        has_file = bool(file_path) and await asyncio.to_thread(os.path.exists, file_path)
        song['streaming'] = bool(song.get('stream_url')) and not has_file and not song.get('is_live')
        self._start_session(guild_id)
        # Set when a saved session is resumed part-way through this song.
        offset = float(song.get('resume_at') or 0)
        if song.get('is_live'):
            offset = 0.0
        resumed = offset > 0 and song.get('play_event_id') is not None
        message = await self._post_player(ctx, song)
        if session != self._session_ids[guild_id]:
            # Stopped while the player was being posted: the clean-up could not see it yet.
            await self._remove_orphan_player(guild_id, message)
            return
        audio_source = self._make_source(guild_id, song, start_offset=offset)
        self.state_manager.update_state(
            guild_id, current_message=message, current_song=song, last_played_song=song, song_started_at=self._clock()
        )
        taste = self.taste_for(guild_id)
        if song.get('video_id'):
            taste.record_played(song['video_id'])
            if not resumed:
                self._record_play_event(guild_id, song, ctx, voice_client)
        if not resumed and song.get('added_by') != self.bot.user.id and song.get('author'):
            taste.record_request(song['author'])

        voice_client.play(audio_source)
        song.pop('resume_at', None)
        song['resumes'] = 0
        self.state_manager.update_state(
            guild_id, consecutive_failures=0, user_stopped=False, force_next=False, auto_paused=False,
            position=offset, skip_votes=set(), playback_ctx=ctx, lyrics=None, preparing=None,
        )
        view = self.ui_manager.get_current_view(guild_id)
        if offset and view:
            view.start_progress_updater(int(song.get('duration') or 0), start_position=int(offset))
        self.prefetcher.schedule(ctx)
        if self.state_manager.get_state(guild_id).show_lyrics:
            self.bot.loop.create_task(self._show_lyrics_for_new_song(guild_id))
        if self.store.get_settings(guild_id).stage_announce:
            self.bot.loop.create_task(self._announce_on_stage(voice_client, song))
        if song.get('stream_url') and not song.get('file_path') and not song.get('is_live'):
            self.prefetcher.download_current(ctx, song)
        # Live streams are watched too, so the queue moves on when one ends or is skipped.
        self.state_manager.cancel_player_loop(guild_id)
        task = self.bot.loop.create_task(self._player_loop(ctx, song, offset))
        self.state_manager.update_state(guild_id, player_loop_task=task)
        if not self._has_listeners(voice_client):
            # Everyone left while this song was being prepared: nobody would ever pause it.
            await self._handle_empty_channel(guild_id, voice_client)

    async def _post_player(self, ctx: PlaybackContext, song: dict) -> Optional[discord.Message]:
        """Posts the player interface; a failure never keeps the song from playing."""
        try:
            return await self.ui_manager.update_player_ui(
                ctx, song, self.state_manager.get_state(ctx.guild.id).current_message, self.youtube, music_cog=self
            )
        except Exception as e:
            await func.report_error(e, f"posting the player in guild {ctx.guild.id}")
            return None

    async def _remove_orphan_player(self, guild_id: int, message: Optional[discord.Message]) -> None:
        """Takes back a player posted for a session that ended while it was being sent."""
        await self.ui_manager.cleanup_view(guild_id)
        if message is None:
            return
        state = self.state_manager.get_state(guild_id)
        state.ui_messages = [other for other in state.ui_messages if other is not message]
        if state.current_message is message:
            state.current_message = None
        try:
            await message.delete()
        except discord.HTTPException as error:
            logger.warning(f"Could not remove an obsolete player panel in guild {guild_id}: {error}")

    async def _handle_after_play(self, ctx: PlaybackContext, song: dict) -> None:
        """Handle cleanup and queue transitions after a song finishes playing.

        Args:
            ctx: The playback context.
            song: The song dictionary that just finished playing.
        """
        guild_id = ctx.guild.id
        refill_later = False

        try:
            state = self.state_manager.get_state(guild_id)
            current_song = state.current_song
            play_mode = self.queue_manager.get_play_mode(guild_id)
            self._record_history(state, song)

            # 只有在非循環且非直播的模式下才刪除檔案
            if play_mode not in [PlayMode.LOOP_SINGLE, PlayMode.LOOP_QUEUE] and not song.get('is_live'):
                file_path = song.get('file_path')
                still_needed = any(
                    queued.get('file_path') == file_path for queued in self.queue_manager.get_queue_snapshot(guild_id)
                )
                if file_path and still_needed:
                    logger.info(f"[音樂] 檔案 {file_path} 仍被佇列中的同一首歌使用，保留。")
                elif file_path:
                    await self.audio_manager.delete_file(guild_id, file_path)
                elif song.get('stream_url'):
                    self._delete_when_downloaded(guild_id, song)

            try:
                # Add more songs from playlist if needed
                queue = self.queue_manager.get_queue(guild_id)
                if queue.qsize() < 5 and self.queue_manager.has_playlist_songs(guild_id):
                    next_songs = await self.queue_manager.get_next_playlist_songs(
                        guild_id,
                        count=5 - queue.qsize()
                    )
                    for next_song_item in next_songs:
                        await self.queue_manager.add_to_queue(guild_id, next_song_item)

                    # Enforce autoplay limit after adding new songs
                    await self.queue_manager.enforce_autoplay_limit(guild_id)

                # Trigger autoplay if enabled and not enough songs in queue
                # With songs already waiting, the next one starts first and the recommendations
                # are looked up behind it.
                if state.autoplay:
                    if self.queue_manager.is_queue_empty(guild_id):
                        await self._trigger_autoplay(ctx, guild_id)
                    else:
                        refill_later = True
            finally:
                # 如果是清單循環模式，將剛播放完的歌曲（包含檔案路徑）重新加入佇列。
                # This comes last so the song goes behind everything else: put back first into an
                # empty queue, it would be the next song and play again before the recommendations.
                # It runs even when filling the queue failed, so the song never drops out of the loop.
                if play_mode == PlayMode.LOOP_QUEUE and current_song:
                    if self.queue_manager.is_shuffle_enabled(guild_id):
                        # Shuffle plays every song once per round, so it waits for the next round.
                        self.queue_manager.finish_for_cycle(guild_id, current_song)
                    else:
                        await self.queue_manager.add_to_queue(guild_id, current_song, force=True)
                    logger.info(f"[音樂] 在清單循環模式下，'{current_song['title']}' 已播完，等待下一輪。")
        except Exception as e:
            # The queue housekeeping failed, but the listeners still want music:
            # report it and carry on with the next song.
            await func.report_error(e, "housekeeping after play")

        # A skip must leave a looped song; play_next handles its own failures and gives up
        # after a bounded number of retries.
        force_new = self.state_manager.get_state(guild_id).force_next
        self.state_manager.update_state(guild_id, force_next=False)
        await self.play_next(ctx, force_new=force_new)
        if refill_later:
            self._spawn(self._trigger_autoplay(ctx, guild_id))

    def _spawn(self, coroutine: Any) -> asyncio.Task:
        """Runs ``coroutine`` in the background, keeping a reference until it ends."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _delete_when_downloaded(self, guild_id: int, song: dict) -> None:
        """Deletes a streamed song's file once its background download has finished.

        The song may end before the download does; deleting right away would find no file
        and leave it behind.
        """
        download = self.prefetcher.current_download(guild_id)
        if download is None or download.done():
            return
        task = asyncio.get_running_loop().create_task(self._remove_after(guild_id, song, download))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _remove_after(self, guild_id: int, song: dict, download: asyncio.Task) -> None:
        """Waits for ``download`` to end and deletes the file it produced."""
        await asyncio.wait([download])
        file_path = song.get('file_path')
        if file_path:
            await self.audio_manager.delete_file(guild_id, file_path)

    async def _trigger_autoplay(self, ctx: PlaybackContext, guild_id: int, notify: bool = False) -> int:
        """根據最後播放的歌曲觸發自動播放，精確填充推薦歌曲至5首，並排除重複。

        Args:
            ctx: The playback context.
            guild_id: The guild to fill the queue for.
            notify: Whether to tell the channel how many songs were added.

        Returns:
            The number of recommended songs added to the queue.
        """
        async with self._autoplay_locks[guild_id]:
            return await self._fill_autoplay(ctx, guild_id, notify)

    async def _fill_autoplay(self, ctx: PlaybackContext, guild_id: int, notify: bool) -> int:
        """Does the work of ``_trigger_autoplay`` (one at a time per guild)."""
        state = self.state_manager.get_state(guild_id)
        session, wanted = self._session_ids[guild_id], state.autoplay

        queue_snapshot = self.queue_manager.get_queue_snapshot(guild_id)
        autoplay_song_count = sum(1 for s in queue_snapshot if s.get('added_by') == self.bot.user.id)

        needed = 5 - autoplay_song_count
        if needed <= 0:
            return 0

        logger.info(f"[音樂] Autoplay 已啟用，需要填充 {needed} 首推薦歌曲。")

        song_to_recommend_from = state.current_song or state.last_played_song
        if not song_to_recommend_from:
            logger.info("[音樂] 沒有可供推薦的歌曲。")
            return 0

        video_id = song_to_recommend_from.get("video_id")
        title = song_to_recommend_from.get("title")
        author = song_to_recommend_from.get("author")
        if not video_id or not title or not author:
            logger.warning("無法觸發自動播放，因為缺少 video_id、title 或 author。")
            return 0

        # 建立一個包含當前歌曲和佇列中所有歌曲ID的集合，以供排除
        taste = self.taste_for(guild_id)
        exclude_ids = {s.get('video_id') for s in queue_snapshot if s.get('video_id')} | taste.played_ids()
        if state.current_song and state.current_song.get('video_id'):
            exclude_ids.add(state.current_song.get('video_id'))

        related_videos, error = await self.youtube.get_related_videos(
            video_id, title, author, ctx, limit=needed, exclude_ids=exclude_ids, taste=taste
        )
        if error:
            logger.warning(f"無法獲取推薦影片: {error}")
            return 0
        if not related_videos:
            return 0
        if session != self._session_ids[guild_id] or (wanted and not state.autoplay):
            return 0  # stopped or switched off while the recommendations were being fetched

        logger.info(f"成功獲取 {len(related_videos)} 首推薦影片，正在加入佇列。")
        for video in related_videos:
            video['added_by'] = self.bot.user.id
            await self.queue_manager.add_to_queue(guild_id, video)
        await self.queue_manager.enforce_autoplay_limit(guild_id)

        if notify:
            text = self.lang_manager.translate(
                str(guild_id), "system", "music", "autoplay", "songs_added", count=len(related_videos)
            )
            await self._send_channel_message(
                ctx, embed=discord.Embed(title=f"🎶 | {text}", color=discord.Color.blue()), delete_after=15
            )
        return len(related_videos)

    def _make_source(self, guild_id: int, song: dict, start_offset: float = 0.0) -> Any:
        """Creates the audio source of ``song`` with the guild's volume and audio effect."""
        state = self.state_manager.get_state(guild_id)
        chain = filter_chain(state.audio_filter, self.store.get_settings(guild_id).normalize)
        if chain:
            return self.audio_manager.create_audio_source(
                song, volume=state.volume, start_offset=start_offset, audio_filter=chain
            )
        return self.audio_manager.create_audio_source(song, volume=state.volume, start_offset=start_offset)

    def _start_session(self, guild_id: int) -> None:
        """Applies the server's default volume when a voice session plays its first song."""
        state = self.state_manager.get_state(guild_id)
        if state.session_started:
            return
        state.session_started = True
        state.volume = self.store.get_settings(guild_id).default_volume / 100

    async def _announce_on_stage(self, voice_client: Any, song: dict) -> None:
        """Sets a stage channel's topic to the song that starts (needs the stage moderator permission)."""
        channel = getattr(voice_client, "channel", None)
        if not isinstance(channel, discord.StageChannel):
            return
        topic = shorten(f"🎵 {song.get('title', '')}", STAGE_TOPIC_WIDTH)
        try:
            if channel.instance is not None:
                await channel.instance.edit(topic=topic)
            else:
                await channel.create_instance(topic=topic)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(f"[音樂] 伺服器 ID: {channel.guild.id}, 無法更新舞台主題（權限不足？）。")

    @staticmethod
    def _record_history(state: Any, song: dict) -> None:
        """Remembers a song that finished or was skipped (not one the previous button left)."""
        if state.going_back:
            state.going_back = False
            return
        if state.history and state.history[-1].get('video_id') == song.get('video_id'):
            return
        state.history.append(song)
        del state.history[:-HISTORY_SIZE]

    async def restart_current(self, guild_id: int, start_offset: float) -> bool:
        """Plays the current song again from ``start_offset`` seconds (seek, effect change).

        A paused song stays paused at the new position.

        Args:
            guild_id: The guild.
            start_offset: Where to start, in seconds of the song.

        Returns:
            Whether a song was restarted.
        """
        state = self.state_manager.get_state(guild_id)
        song = state.current_song
        ctx = state.playback_ctx
        voice_client = self.get_voice_client(guild_id)
        if not song or ctx is None or voice_client is None or not voice_client.is_connected():
            return False
        was_paused = voice_client.is_paused()
        self.state_manager.cancel_player_loop(guild_id)
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()
        offset = 0.0 if song.get('is_live') else max(0.0, start_offset)
        voice_client.play(self._make_source(guild_id, song, start_offset=offset))
        if was_paused:
            voice_client.pause()
        self.state_manager.update_state(guild_id, position=offset, user_stopped=False)
        view = self.ui_manager.get_current_view(guild_id)
        if view and not song.get('is_live'):
            view.start_progress_updater(int(song.get('duration') or 0), start_position=int(offset))
        task = asyncio.get_running_loop().create_task(self._player_loop(ctx, song, offset))
        self.state_manager.update_state(guild_id, player_loop_task=task)
        return True

    def _get_guild_folder(self, guild_id: int) -> tuple:
        """Get guild queue and folder"""
        return self.queue_manager.get_guild_queue_and_folder(guild_id)

    # --- Callback Getters ---
    def get_queue_manager(self) -> QueueManager:
        return self.queue_manager

    def get_state_manager(self) -> StateManager:
        return self.state_manager

    def get_voice_client(self, guild_id: int) -> Optional[discord.VoiceClient]:
        guild = self.bot.get_guild(guild_id)
        return guild.voice_client if guild else None

    def get_lang_manager(self) -> Optional[LanguageManager]:
        return self.lang_manager

    async def _reply_control_denied(self, interaction: discord.Interaction, result: Any) -> None:
        """Tell the user why a control was refused (ephemeral).

        Args:
            interaction: The interaction that triggered the control.
            result: The failed ``ActionResult`` returned by the service.
        """
        guild_id = str(interaction.guild.id)
        if result.reason == "not_in_bot_channel":
            text = self.lang_manager.translate(guild_id, "system", "music", "controls", "not_in_channel")
        elif result.reason == "nothing_playing":
            text = self.lang_manager.translate(guild_id, "system", "music", "controls", "no_music")
        else:
            text = self.lang_manager.translate(guild_id, "system", "music", "ai_errors", result.reason, detail=result.detail)
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def _ensure_can_control(self, interaction: discord.Interaction) -> bool:
        """Check that the user may change playback (shares the bot's channel, is a DJ).

        Without a voice client there is nothing to protect from listeners, so the
        handler's own "nothing is playing" reply applies; the DJ rule still holds.

        Args:
            interaction: The interaction that triggered the control.

        Returns:
            ``True`` when the control may proceed; otherwise an ephemeral
            explanation has been sent and ``False`` is returned.
        """
        denied = self.service.check_control(PlaybackContext.from_interaction(interaction), require_connection=False)
        if denied is None:
            return True
        await self._reply_menu_failure(interaction, denied)
        return False

    # --- Callback Handlers ---
    async def handle_previous(self, interaction: discord.Interaction):
        """Goes back to the previous song (or starts the current one over)."""
        guild_id = interaction.guild.id
        result = await self.service.previous(PlaybackContext.from_interaction(interaction))
        if not result.ok:
            await self._reply_menu_failure(interaction, result)
            return
        view = self.ui_manager.get_current_view(guild_id)
        if view:
            key = "replayed" if result.data.get("replayed") else "previous"
            await view.update_embed(
                interaction,
                self.lang_manager.translate(str(guild_id), "system", "music", "controls", key, user=interaction.user.display_name)
            )

    async def handle_seek_step(self, interaction: discord.Interaction, seconds: int):
        """Rewinds (negative) or fast-forwards the current song from the player's buttons."""
        guild_id = interaction.guild.id
        result = await self.service.seek(PlaybackContext.from_interaction(interaction), seconds, relative=True)
        if not result.ok:
            await self._reply_menu_failure(interaction, result)
            return
        view = self.ui_manager.get_current_view(guild_id)
        if view:
            key = "rewound" if seconds < 0 else "forwarded"
            await view.update_embed(interaction, self.lang_manager.translate(
                str(guild_id), "system", "music", "controls", key,
                user=interaction.user.display_name, seconds=abs(seconds), position=format_clock(result.data["position"]),
            ))

    async def handle_toggle_playback(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        voice_client = self.get_voice_client(guild_id)
        view = self.ui_manager.get_current_view(guild_id)
        if not voice_client or not view:
            return

        ctx = PlaybackContext.from_interaction(interaction)
        if voice_client.is_playing():
            result = await self.service.pause(ctx, refresh_buttons=False)
            message_key = "paused"
        elif voice_client.is_paused():
            result = await self.service.resume(ctx, refresh_buttons=False)
            message_key = "resumed"
        else:
            return

        if not result.ok:
            await self._reply_control_denied(interaction, result)
            return
        await view.update_embed(interaction, self.lang_manager.translate(str(guild_id), "system", "music", "controls", message_key, user=interaction.user.name))
        await view.update_button_state()

    async def handle_skip(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        voice_client = self.get_voice_client(guild_id)
        if not voice_client:
            await interaction.response.send_message(self.lang_manager.translate(str(guild_id), "system", "music", "controls", "no_music"), ephemeral=True)
            return

        result = await self.service.skip(PlaybackContext.from_interaction(interaction), refresh_buttons=False)
        if not result.ok:
            await self._reply_control_denied(interaction, result)
            return

        view = self.ui_manager.get_current_view(guild_id)
        if result.data.get("voted"):
            if view:
                await view.update_embed(interaction, self.lang_manager.translate(
                    str(guild_id), "system", "music", "controls", "skip_voted",
                    user=interaction.user.display_name, votes=result.data["votes"], required=result.data["required"],
                ))
            return
        if view:
            await view.update_embed(interaction, self.lang_manager.translate(str(guild_id), "system", "music", "controls", "skipped", user=interaction.user.name))
            await view.update_button_state()

    async def handle_stop(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        voice_client = self.get_voice_client(guild_id)

        if not voice_client:
            await interaction.response.send_message(self.lang_manager.translate(str(guild_id), "system", "music", "controls", "no_music"), ephemeral=True)
            return

        result = await self.service.stop(PlaybackContext.from_interaction(interaction))
        if not result.ok:
            await self._reply_control_denied(interaction, result)
            return

        # Send a final confirmation message
        stopped_text = self.lang_manager.translate(str(guild_id), "system", "music", "controls", "stopped", user=interaction.user.name)
        embed = discord.Embed(title=f"{stopped_text}", color=discord.Color.red())

        # Check if the interaction is already responded to
        if not interaction.response.is_done():
            await interaction.response.send_message(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)

    async def handle_set_mode(self, interaction: discord.Interaction, mode: str):
        """Sets the loop mode chosen in the player's menu."""
        guild_id = interaction.guild.id
        result = await self.service.set_mode(PlaybackContext.from_interaction(interaction), mode)
        view = self.ui_manager.get_current_view(guild_id)
        if not result.ok:
            await self._reply_menu_failure(interaction, result)
            if view:
                # Put the menu back on the mode that is really in effect.
                await view.update_button_state()
            return
        mode_name = self.lang_manager.translate(str(guild_id), "commands", "mode", "choices", mode)
        if view:
            await view.update_embed(interaction, self.lang_manager.translate(
                str(guild_id), "system", "music", "controls", "mode_changed", user=interaction.user.display_name, mode=mode_name
            ))

    async def handle_set_filter(self, interaction: discord.Interaction, name: str):
        """Applies the audio effect chosen in the player's menu."""
        guild_id = interaction.guild.id
        if not interaction.response.is_done():
            await interaction.response.defer()
        result = await self.service.set_filter(PlaybackContext.from_interaction(interaction), name)
        view = self.ui_manager.get_current_view(guild_id)
        if not result.ok:
            await self._reply_menu_failure(interaction, result)
            if view:
                await view.update_button_state()
            return
        effect = self.lang_manager.translate(str(guild_id), "system", "music", "filters", name)
        if view:
            await view.update_embed(interaction, self.lang_manager.translate(
                str(guild_id), "system", "music", "controls", "filter_changed", user=interaction.user.display_name, effect=effect
            ))

    async def handle_toggle_lyrics(self, interaction: discord.Interaction):
        """Shows or hides the synced lyrics on the player (a switch, like the queue button)."""
        guild_id = interaction.guild.id
        denied = self.service.check_control(PlaybackContext.from_interaction(interaction), permission="listener")
        if denied:
            await self._reply_menu_failure(interaction, denied)
            return
        view = self.ui_manager.get_current_view(guild_id)
        state = self.state_manager.get_state(guild_id)
        state.show_lyrics = not state.show_lyrics
        if not interaction.response.is_done():
            await interaction.response.defer()
        if state.show_lyrics:
            await self.current_lyrics(guild_id)
        if view:
            self.refresh_lyrics_field(view)
            await view.update_embed(interaction, view.current_embed.title if view.current_embed else "", view.current_embed.color if view.current_embed else discord.Color.blue())
            await view.update_button_state()

    async def current_lyrics(self, guild_id: int) -> Optional[Any]:
        """Returns the lyrics of the song that is playing, looking them up once per song."""
        state = self.state_manager.get_state(guild_id)
        song = state.current_song
        if not song or not music_config.lyrics.enabled:
            return None
        if state.lyrics and state.lyrics[0] == song.get('video_id'):
            return state.lyrics[1]
        found = await self.lyrics.for_song(song)
        current = state.current_song
        if current and current.get('video_id') == song.get('video_id'):
            state.lyrics = (song.get('video_id'), found)
        return found

    def refresh_lyrics_field(self, view: Any) -> bool:
        """Puts the lines around the current position on the player (or removes the field).

        Returns:
            Whether the lyrics are shown.
        """
        embed = getattr(view, "current_embed", None)
        if embed is None:
            return False
        guild_id = view.guild.id
        guild_id_str = str(guild_id)
        state = self.state_manager.get_state(guild_id)
        name = self.lang_manager.translate(guild_id_str, "system", "music", "player", "lyrics")
        song = state.current_song
        if not state.show_lyrics or not song:
            remove_queue_field(embed, name)
            return False
        lyrics = state.lyrics[1] if state.lyrics and state.lyrics[0] == song.get('video_id') else None
        if state.lyrics is None or state.lyrics[0] != song.get('video_id'):
            text = self.lang_manager.translate(guild_id_str, "system", "music", "lyrics", "loading")
        elif lyrics is None:
            text = self.lang_manager.translate(guild_id_str, "system", "music", "lyrics", "not_found")
        elif not lyrics.synced:
            text = self.lang_manager.translate(guild_id_str, "system", "music", "lyrics", "not_synced")
        else:
            shown_at = state.position + self.lyrics.settings.offset_seconds
            text = synced_excerpt(lyrics, shown_at)
            state.lyrics_line = lyrics.line_index(shown_at)
        set_queue_field(embed, name, text)
        return True

    def lyrics_line_changed(self, view: Any) -> bool:
        """Tells whether the sung line is no longer the one the player shows.

        The player panel uses this to edit the message exactly when a line changes instead of
        on a timer, so the lines do not lag by up to the timer's interval.

        Args:
            view: The player view (only its guild is used).

        Returns:
            True when synced lyrics are shown and the line for the current position differs from
            the line drawn last.
        """
        state = self.state_manager.get_state(view.guild.id)
        song = state.current_song
        if not state.show_lyrics or not song or state.lyrics is None or state.lyrics[0] != song.get('video_id'):
            return False
        lyrics = state.lyrics[1]
        if lyrics is None or not lyrics.synced:
            return False
        return lyrics.line_index(state.position + self.lyrics.settings.offset_seconds) != state.lyrics_line

    async def _show_lyrics_for_new_song(self, guild_id: int) -> None:
        """Looks up the new song's lyrics while the synced lyrics are switched on."""
        try:
            await self.current_lyrics(guild_id)
            view = self.ui_manager.get_current_view(guild_id)
            if view and view.message and view.current_embed and self.refresh_lyrics_field(view):
                await view.message.edit(embed=view.current_embed, view=view)
        except discord.HTTPException:
            pass
        except Exception as e:
            await func.report_error(e, "loading lyrics for the player")

    async def handle_toggle_shuffle(self, interaction: discord.Interaction):
        if not await self._ensure_can_control(interaction):
            return
        guild_id = interaction.guild.id
        is_shuffle = self.queue_manager.toggle_shuffle(guild_id)
        status_key = "enabled" if is_shuffle else "disabled"
        status = self.lang_manager.translate(str(guild_id), "commands", "shuffle", "responses", status_key)
        
        view = self.ui_manager.get_current_view(guild_id)
        if view:
            await view.update_button_state()
            await view.update_embed(interaction, self.lang_manager.translate(str(guild_id), "system", "music", "controls", "shuffle_toggled", user=interaction.user.name, status=status))

    async def handle_show_queue(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        view = self.ui_manager.get_current_view(guild_id)
        if not view or not view.current_embed:
            await interaction.response.send_message(self.lang_manager.translate(str(guild_id), "system", "music", "controls", "update_failed"), ephemeral=True)
            return

        state = self.state_manager.get_state(guild_id)
        state.show_queue = not state.show_queue
        queue_name = self.lang_manager.translate(str(guild_id), "system", "music", "player", "queue")
        if state.show_queue:
            set_queue_field(view.current_embed, queue_name, await self.get_queue_text(guild_id))
        else:
            remove_queue_field(view.current_embed, queue_name)
        await view.update_embed(interaction, view.current_embed.title, view.current_embed.color)
        await view.update_button_state()

    async def handle_toggle_autoplay(self, interaction: discord.Interaction):
        """切換自動播放模式"""
        if not await self._ensure_can_control(interaction):
            return
        guild_id = interaction.guild.id
        state = self.state_manager.get_state(guild_id)
        state.autoplay = not state.autoplay
        self.state_manager.update_state(guild_id, autoplay=state.autoplay)
        logger.info(f"[音樂] 伺服器 ID: {interaction.guild.id}, Autoplay 狀態切換為: {state.autoplay}")

        view = self.ui_manager.get_current_view(guild_id)
        if view:
            await view.update_button_state()

        status_key = "enabled" if state.autoplay else "disabled"
        status_str = self.lang_manager.translate(str(guild_id), "system", "music", "autoplay", status_key)
        
        title = self.lang_manager.translate(str(guild_id), "system", "music", "autoplay", "toggled", user=interaction.user.name, status=status_str)
        
        await interaction.response.send_message(f"✅ | {title}", ephemeral=True)

        if not state.autoplay:
            return

        self.start_autoplay_if_needed(PlaybackContext.from_interaction(interaction), guild_id)

    def start_autoplay_if_needed(self, ctx: PlaybackContext, guild_id: int) -> None:
        """Gets recommendations going right after autoplay was switched on.

        Args:
            ctx: The playback context.
            guild_id: The guild.
        """
        voice_client = ctx.guild.voice_client
        if voice_client and self._is_idle(voice_client):
            # Nothing playing: play_next fills the empty queue through autoplay itself.
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 觸發閒置時的 Autoplay。")
            self.bot.loop.create_task(self.play_next(ctx))
        elif self.queue_manager.is_queue_empty(guild_id):
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, Autoplay 已啟用且待播清單為空，立即觸發推薦填充。")
            self.bot.loop.create_task(self._trigger_autoplay(ctx, guild_id, notify=True))

    def _requester_label(self, guild_id_str: str, item: Dict[str, Any]) -> str:
        """Names who queued a song: the requester, or "recommended" for the bot's own picks.

        Args:
            guild_id_str: The guild (for the language).
            item: The queue entry.

        Returns:
            The label, or an empty string when the requester is unknown.
        """
        if item.get("added_by") == self.bot.user.id:
            return self.lang_manager.translate(guild_id_str, "system", "music", "controls", "recommended")
        requester = item.get("requester")
        return str(getattr(requester, "display_name", None) or getattr(requester, "name", None) or "")

    def queue_menu_options(self, guild_id: int) -> List[discord.SelectOption]:
        """Builds the player menus' options: the first 25 queued songs, in order.

        Args:
            guild_id: The guild.

        Returns:
            One option per song (value: its video ID), empty when the queue is.
        """
        guild_id_str = str(guild_id)
        options: List[discord.SelectOption] = []
        seen = set()
        for i, item in enumerate(self.queue_manager.get_queue_snapshot(guild_id)[:QUEUE_MENU_LIMIT], 1):
            video_id = item.get("video_id")
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            minutes, seconds = divmod(float(item.get("duration") or 0), 60)
            requester = self._requester_label(guild_id_str, item)
            description = f"{int(minutes):02d}:{int(seconds):02d}" + (f" · {requester}" if requester else "")
            options.append(discord.SelectOption(
                label=shorten(f"{i}. {item['title']}", QUEUE_MENU_LABEL_WIDTH),
                value=video_id,
                description=shorten(description, QUEUE_MENU_LABEL_WIDTH),
            ))
        return options

    async def handle_queue_select(self, interaction: discord.Interaction, action: str, video_id: str) -> None:
        """Plays the chosen queued song next, or removes it, from the player's menus.

        Args:
            interaction: The menu interaction.
            action: ``"play_next"`` or ``"remove"``.
            video_id: The chosen song.
        """
        guild_id = interaction.guild.id
        ctx = PlaybackContext.from_interaction(interaction)
        if action == "play_next":
            result = await self.service.play_queued_next(ctx, video_id)
            message_key = "queue_played_next"
        else:
            result = await self.service.remove_queued(ctx, video_id)
            message_key = "queue_removed"
        if not result.ok:
            await self._reply_menu_failure(interaction, result)
            return

        view = self.ui_manager.get_current_view(guild_id)
        if view:
            await view.refresh_queue_field()
            title = self.lang_manager.translate(
                str(guild_id), "system", "music", "controls", message_key,
                user=interaction.user.display_name, title=shorten(result.data["title"], QUEUE_TITLE_WIDTH),
            )
            await view.update_embed(interaction, title)
            await view.update_button_state()

    async def _reply_menu_failure(self, interaction: discord.Interaction, result: Any) -> None:
        """Tells the user (only them) why a queue menu action did nothing."""
        guild_id = str(interaction.guild.id)
        if result.reason == "not_in_bot_channel":
            text = self.lang_manager.translate(guild_id, "system", "music", "controls", "not_in_channel")
        else:
            text = self.lang_manager.translate(guild_id, "system", "music", "ai_errors", result.reason, detail=result.detail)
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def get_queue_text(self, guild_id: int) -> str:
        """Generates the text for the queue display.

        The song that is playing is not listed: the player interface already shows it.

        Args:
            guild_id: The guild.

        Returns:
            The number of queued songs and one line per song (title, length, requester).
        """
        guild_id_str = str(guild_id)
        queue_items = self.queue_manager.get_queue_snapshot(guild_id)
        if not queue_items:
            return self.lang_manager.translate(guild_id_str, "system", "music", "player", "queue_empty")

        total = self.lang_manager.translate(
            guild_id_str, "system", "music", "controls", "queue_total", count=len(queue_items)
        )
        text = f"{total}\n"
        for i, item in enumerate(queue_items, 1):
            minutes, seconds = divmod(float(item.get("duration") or 0), 60)
            requester = self._requester_label(guild_id_str, item)
            suffix = f" · {requester}" if requester else ""
            line = f"{i}. {shorten(item['title'], QUEUE_TITLE_WIDTH)} | {int(minutes):02d}:{int(seconds):02d}{suffix}\n"

            # Check if adding the current line exceeds embed field limit (1024 chars).
            # Keep a 100 character buffer for the "more songs" localized suffix.
            if len(text) + len(line) + 100 > 1024:
                remaining_count = len(queue_items) - i + 1
                text += self.lang_manager.translate(
                    guild_id_str, "system", "music", "player", "more_songs", count=remaining_count
                )
                break

            text += line

        return text

    async def _cleanup_voice_session(self, guild_id: int):
        """Cleans up the voice session for a guild."""
        async with self._session_locks[guild_id]:
            await self._cleanup_locked(guild_id)

    async def _cleanup_locked(self, guild_id: int) -> None:
        """``_cleanup_voice_session`` for a caller that holds the session lock."""
        self._session_ids[guild_id] += 1
        # A shutdown keeps the saved player: it is what the next start resumes.
        if not self._is_closing():
            self._saved_sessions.discard(guild_id)
            self.sessions.delete(guild_id)
        voice_client = self.get_voice_client(guild_id)
        state = self.state_manager.get_state(guild_id)

        # Stop the loop before any network operation can let it act on this session.
        self.state_manager.cancel_player_loop(guild_id)
        # Stop playback and disconnect
        if voice_client:
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
            try:
                if voice_client.is_connected():
                    await asyncio.wait_for(voice_client.disconnect(), timeout=30)
                else:
                    await asyncio.wait_for(voice_client.disconnect(force=True), timeout=30)
            except (discord.DiscordException, asyncio.TimeoutError, OSError) as error:
                logger.error(f"Voice disconnect failed in guild {guild_id}", exception=error, exc_info=True)
                # Remove an unusable client from discord.py's voice-client registry.
                voice_client.cleanup()

        # Clean up all UI messages. The progress updater re-posts the panel every few minutes and
        # only the view knows the newest copy, so it is deleted too.
        panels = list(state.ui_messages)
        view = self.ui_manager.get_current_view(guild_id)
        live_panel = getattr(view, "message", None)
        if live_panel is not None and all(live_panel is not message for message in panels):
            panels.append(live_panel)
        await self.ui_manager.cleanup_view(guild_id)
        for message in panels:
            try:
                await asyncio.wait_for(message.delete(), timeout=30)
            except (discord.HTTPException, asyncio.TimeoutError) as error:
                logger.warning(f"Failed to remove a player panel in guild {guild_id}: {error}")

        # Clear queue and state.
        await self.prefetcher.cancel(guild_id)
        self.queue_manager.clear_queue(guild_id)
        self.queue_manager.set_playlist(guild_id, [])
        _, folder = self._get_guild_folder(guild_id)
        await self.audio_manager.cleanup_guild_files(guild_id, folder)
        self.state_manager.update_state(
            guild_id, current_song=None, preparing=None, last_played_song=None, current_message=None, current_view=None, ui_messages=[],
            history=[], going_back=False, skip_votes=set(), position=0.0, playback_ctx=None, audio_filter="off",
            lyrics=None, session_started=False,
        )
        logger.info(f"[音樂] 伺服器 ID: {guild_id}, 已清理語音會話。")

    async def _cancel_disconnect_timer(self, guild_id: int):
        """Cancels the disconnect timer for a guild."""
        if guild_id in self.disconnect_timers:
            self.disconnect_timers[guild_id].cancel()
            del self.disconnect_timers[guild_id]
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 已取消閒置斷線計時器。")

    async def _start_disconnect_timer(self, guild_id: int, delay: float = PAUSED_DISCONNECT_SECONDS):
        """Starts the idle-disconnect timer for a guild.

        Args:
            guild_id: The guild to disconnect from.
            delay: Seconds to wait before disconnecting.
        """
        await self._cancel_disconnect_timer(guild_id) # Cancel any existing timer
        if self.store.get_settings(guild_id).stay_247:
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 24/7 模式開啟，不啟動閒置斷線計時器。")
            return

        logger.info(f"[音樂] 伺服器 ID: {guild_id}, 啟動 {delay:g} 秒閒置斷線計時器。")
        self.disconnect_timers[guild_id] = asyncio.get_running_loop().create_task(
            self._disconnect_after_delay(guild_id, delay)
        )

    async def _disconnect_after_delay(self, guild_id: int, delay: float = PAUSED_DISCONNECT_SECONDS):
        """Disconnects the bot after ``delay`` seconds unless a song is playing again.

        Args:
            guild_id: The guild to disconnect from.
            delay: Seconds to wait before checking.
        """
        await asyncio.sleep(delay)

        voice_client = self.get_voice_client(guild_id)
        nobody_listening = voice_client is not None and not self._has_listeners(voice_client)
        if self._pending_requests[guild_id] and not nobody_listening:
            # A request is being looked up; it restarts the timer if nothing comes of it.
            if self.disconnect_timers.get(guild_id) is asyncio.current_task():
                del self.disconnect_timers[guild_id]
            return
        if voice_client and voice_client.is_connected() and (not voice_client.is_playing() or nobody_listening):
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 閒置超過 {delay:g} 秒，自動斷線。")
            # Leaving the channel triggers on_voice_state_update, which cancels the guild's timer;
            # unregister first so that does not cancel this running task mid-cleanup.
            if self.disconnect_timers.get(guild_id) is asyncio.current_task():
                del self.disconnect_timers[guild_id]

            # Find a channel to send the message
            state = self.state_manager.get_state(guild_id)
            channel = None
            if state.current_message:
                channel = state.current_message.channel
            
            await self._cleanup_voice_session(guild_id)
            
            if channel:
                idle_disconnect_msg = self.lang_manager.translate(str(guild_id), "system", "music", "status", "idle_disconnect")
                embed = discord.Embed(title=f"😴 | {idle_disconnect_msg}", color=discord.Color.orange())
                try:
                    await channel.send(embed=embed, delete_after=60)
                except discord.errors.Forbidden:
                    logger.warning(f"[音樂] 伺服器 ID: {guild_id}, 無法發送閒置斷線訊息（權限不足）。")
        else:
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 閒置斷線計時器觸發，但機器人已非暫停狀態，取消操作。")

        # Clean up the timer task from the dictionary
        if guild_id in self.disconnect_timers:
            del self.disconnect_timers[guild_id]

    async def stay_in(self, guild: Any, channel: Any) -> bool:
        """Joins (or moves to, when idle) the 24/7 channel and stops any idle-disconnect timer.

        Returns:
            Whether the bot is now in a voice channel of the guild.
        """
        voice_client = guild.voice_client
        try:
            if voice_client is None:
                await channel.connect()
            elif voice_client.channel != channel and self._is_idle(voice_client):
                await voice_client.move_to(channel)
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
            logger.error(f"[音樂] 伺服器 ID: {guild.id}, 無法加入 24/7 頻道。", exc_info=True)
            return False
        await self._cancel_disconnect_timer(guild.id)
        return guild.voice_client is not None

    async def leave_if_idle(self, guild_id: int) -> None:
        """Starts the usual idle disconnect after 24/7 was turned off, if nothing is going on."""
        voice_client = self.get_voice_client(guild_id)
        if voice_client is None or not voice_client.is_connected():
            return
        if self._is_idle(voice_client) and self.queue_manager.is_queue_empty(guild_id):
            await self._start_disconnect_timer(guild_id, QUEUE_END_DISCONNECT_SECONDS)
        elif voice_client.is_paused() or not self._has_listeners(voice_client):
            await self._start_disconnect_timer(
                guild_id, PAUSED_DISCONNECT_SECONDS if self._has_listeners(voice_client) else EMPTY_CHANNEL_DISCONNECT_SECONDS
            )

    # --- Saved players: a restart or deploy carries on where it stopped ---

    async def cog_load(self) -> None:
        self._session_saver = asyncio.get_running_loop().create_task(self._save_sessions_forever())

    async def cog_unload(self) -> None:
        if self._session_saver:
            self._session_saver.cancel()
        self.save_sessions()
        self.sessions.flush()

    def _is_closing(self) -> bool:
        is_closed = getattr(self.bot, "is_closed", None)
        return bool(is_closed and is_closed())

    async def _save_sessions_forever(self) -> None:
        while True:
            await asyncio.sleep(SESSION_SAVE_SECONDS)
            try:
                self.save_sessions()
            except Exception as e:
                await func.report_error(e, "saving the music players")

    def save_sessions(self) -> None:
        """Saves every active player and forgets the ones that ended."""
        guild_ids = set(self.state_manager.states) | set(self.queue_manager.guild_queues)
        for guild_id in guild_ids:
            voice_client = self.get_voice_client(guild_id)
            if voice_client is not None and not voice_client.is_connected():
                continue  # discord.py is reconnecting: keep what was saved
            snapshot = self._snapshot(guild_id, voice_client) if voice_client is not None else None
            if snapshot is not None:
                self.sessions.save(guild_id, snapshot)
                self._saved_sessions.add(guild_id)
            elif guild_id in self._saved_sessions:
                self._saved_sessions.discard(guild_id)
                self.sessions.delete(guild_id)

    def _snapshot(self, guild_id: int, voice_client: Any) -> Optional[dict]:
        """What is needed to resume the guild's player, or None when there is nothing to resume."""
        state = self.state_manager.get_state(guild_id)
        song = state.current_song
        queued = self.queue_manager.get_queue_snapshot(guild_id)
        buffered = self.queue_manager.guild_playlists.get(guild_id, [])
        ctx = state.playback_ctx
        channel_id, voice_id = _channel_id(ctx), _channel_id(voice_client)
        preparing = state.preparing
        if preparing:
            song = preparing  # the current song, if any, is over; this one is about to start
        if not (song or queued or buffered) or channel_id is None or voice_id is None:
            return None
        current = session_store.dump_song(song) if song else None
        duration = (song or {}).get("duration") or 0
        if current and not preparing and duration and state.position >= duration - 3:
            current = None  # it is as good as over
        if current and (not preparing or preparing.get("resume_at")):
            current["resume_at"] = preparing["resume_at"] if preparing else state.position
            current["play_event_id"] = song.get("play_event_id")
        settings = self.queue_manager.get_guild_settings(guild_id)
        return {
            "voice_channel_id": voice_id,
            "text_channel_id": channel_id,
            "current": current,
            "paused": voice_client.is_paused() and not state.auto_paused,
            "queue": [session_store.dump_song(item) for item in queued],
            "playlist": [session_store.dump_song(item) for item in buffered],
            "finished": [session_store.dump_song(item) for item in self.queue_manager.guild_finished.get(guild_id, [])],
            "play_mode": self.queue_manager.get_play_mode(guild_id).value,
            "shuffle": bool(settings["shuffle"]),
            "autoplay": state.autoplay,
            "volume": state.volume,
            "audio_filter": state.audio_filter,
            "show_queue": state.show_queue,
            "show_lyrics": state.show_lyrics,
        }

    async def restore_sessions(self) -> None:
        """Resumes the players saved before a restart, where people are still listening."""
        for guild_id, snapshot, saved_at in self.sessions.load_all():
            # Forgotten first: a player that cannot be resumed must not be retried forever.
            self.sessions.delete(guild_id)
            if time.time() - saved_at > SESSION_RESTORE_MAX_AGE_SECONDS:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.voice_client is not None:
                continue
            voice_channel = guild.get_channel(snapshot["voice_channel_id"])
            text_channel = guild.get_channel_or_thread(snapshot["text_channel_id"])
            if voice_channel is None or text_channel is None:
                continue
            if not any(not member.bot for member in voice_channel.members):
                continue
            try:
                await self._restore_session(guild, voice_channel, text_channel, snapshot)
            except Exception as e:
                await func.report_error(e, f"resuming the music player of guild {guild_id}")

    async def _restore_session(self, guild: Any, voice_channel: Any, text_channel: Any, snapshot: dict) -> None:
        guild_id = guild.id
        await self.connect_voice(guild, voice_channel)
        # A download cut off by the shutdown would be taken for the whole song.
        _, folder = self._get_guild_folder(guild_id)
        await self.audio_manager.cleanup_guild_files(guild_id, folder)

        self.state_manager.update_state(
            guild_id, autoplay=snapshot["autoplay"], volume=snapshot["volume"], session_started=True,
            audio_filter=snapshot["audio_filter"], show_queue=snapshot["show_queue"],
            show_lyrics=snapshot["show_lyrics"],
        )
        self.queue_manager.get_guild_settings(guild_id).update(
            play_mode=snapshot["play_mode"], shuffle=snapshot["shuffle"]
        )
        current = snapshot["current"]
        songs = ([current] if current else []) + snapshot["queue"]
        queue = self.queue_manager.get_queue(guild_id)
        for data in songs:
            queue.put_nowait(session_store.load_song(data, guild))
        self.queue_manager.set_playlist(guild_id, [session_store.load_song(d, guild) for d in snapshot["playlist"]])
        self.queue_manager.guild_finished[guild_id] = [
            session_store.load_song(d, guild) for d in snapshot["finished"]
        ]

        requester = guild.get_member((current or {}).get("requester_id") or 0) or guild.me
        ctx = PlaybackContext(guild=guild, channel=text_channel, user=requester)
        self.state_manager.update_state(guild_id, playback_ctx=ctx)
        if self.lang_manager is None:
            self.lang_manager = self.bot.get_cog("LanguageManager")
        text = self.lang_manager.translate(str(guild_id), "system", "music", "status", "restored")
        await self._send_channel_message(
            ctx, embed=discord.Embed(title=f"🔄 | {text}", color=discord.Color.blue()), delete_after=30
        )
        await self.play_next(ctx, force_new=True)
        voice_client = guild.voice_client
        if snapshot["paused"] and voice_client and voice_client.is_playing():
            voice_client.pause()
        logger.info(f"[音樂] 伺服器 ID: {guild_id}, 已恢復重啟前的播放清單。")

    @commands.Cog.listener()
    async def on_ready(self):
        """Resumes the saved players and rejoins the 24/7 voice channels after a restart."""
        if not self._sessions_restored:
            self._sessions_restored = True
            await self.restore_sessions()
        for guild_id, channel_id in self.store.guilds_staying().items():
            guild = self.bot.get_guild(guild_id)
            channel = guild.get_channel(channel_id) if guild else None
            if channel is None or guild.voice_client is not None:
                continue
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 24/7 模式：重新加入語音頻道。")
            await self.stay_in(guild, channel)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Handle voice state changes, including auto-pause and auto-disconnect."""
        # Ignore bot's own state changes unless it's a disconnect
        if member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                # Bot was disconnected
                guild_id = member.guild.id
                # If discord.py still has a voice_client, it's internally retrying — don't clean up yet
                if member.guild.voice_client is not None:
                    self._spawn(self._watch_lost_connection(guild_id, self._session_ids[guild_id]))
                    return
                logger.info(f"[音樂] 偵測到機器人被動斷線於伺服器 {member.guild.name}。")
                await self._cleanup_if_gone(guild_id)
            return

        # Check the voice channel the bot is in
        voice_client = member.guild.voice_client
        if not voice_client or not voice_client.channel:
            return

        # Check if the state change happened in the bot's channel
        if before.channel == voice_client.channel or after.channel == voice_client.channel:
            # Get the number of human members in the channel
            human_members = [m for m in voice_client.channel.members if not m.bot]
            
            if not human_members:
                await self._handle_empty_channel(member.guild.id, voice_client)

            else:
                # Someone is in the channel, resume if paused
                if voice_client.is_paused():
                    # Only resume a pause the bot made itself; a user's pause stays.
                    if self.state_manager.get_state(member.guild.id).auto_paused:
                        logger.info(f"[音樂] 伺服器 ID: {member.guild.id}, 有使用者加入，自動恢復播放。")
                        voice_client.resume()
                        self.state_manager.update_state(member.guild.id, auto_paused=False)
                        await self._cancel_disconnect_timer(member.guild.id)

                        view = self.ui_manager.get_current_view(member.guild.id)
                        if view:
                            await view.update_button_state()

    async def _cleanup_if_gone(self, guild_id: int, session: Optional[int] = None,
                               stale_client: Optional[Any] = None) -> bool:
        """Cleans up a missing or expired disconnected voice client.

        Returns:
            Whether the expired session was cleaned up.
        """
        async with self._session_locks[guild_id]:
            if session is not None and session != self._session_ids[guild_id]:
                return False
            voice_client = self.get_voice_client(guild_id)
            if voice_client is not None and (voice_client is not stale_client or voice_client.is_connected()):
                return False  # A new request joined or the connection recovered.
            await self._cancel_disconnect_timer(guild_id)
            await self._cleanup_locked(guild_id)
            return True

    async def _watch_lost_connection(self, guild_id: int, session: int) -> None:
        """Cleans up once discord.py has given up a connection it was still holding on to.

        After a kick it needs a moment to close the connection, and it sends no second event.
        """
        for waited in range(VOICE_RECONNECT_TIMEOUT_SECONDS):
            if self._session_ids[guild_id] != session:
                return
            voice_client = self.get_voice_client(guild_id)
            if voice_client is None:
                break
            if waited >= VOICE_RECONNECT_GRACE_SECONDS and voice_client.is_connected():
                return  # reconnected
            await asyncio.sleep(1)
        await self._cleanup_if_gone(guild_id, session, voice_client)

    @staticmethod
    def _has_listeners(voice_client: Any) -> bool:
        """Tells whether any human is in the voice channel the bot is in."""
        channel = getattr(voice_client, "channel", None)
        return any(not member.bot for member in getattr(channel, "members", []))

    async def _handle_empty_channel(self, guild_id: int, voice_client: Any) -> None:
        """Makes the bot leave a voice channel nobody is in.

        A playing song is paused (and resumes if someone comes back). Whatever the player
        is doing - playing, paused by a user, or between two songs - a disconnect timer
        runs, unless one that will fire sooner is already running.

        Args:
            guild_id: The guild.
            voice_client: The bot's voice client in that guild.
        """
        if voice_client.is_playing():
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 頻道內無人，自動暫停播放。")
            voice_client.pause()
            self.state_manager.update_state(guild_id, auto_paused=True)
            # Update UI button state (progress updater handles paused state on its own)
            view = self.ui_manager.get_current_view(guild_id)
            if view:
                await view.update_button_state()
        timer = self.disconnect_timers.get(guild_id)
        if timer is None or timer.done():
            logger.info(f"[音樂] 伺服器 ID: {guild_id}, 頻道內無人，{EMPTY_CHANNEL_DISCONNECT_SECONDS} 秒後離開。")
            await self._start_disconnect_timer(guild_id, EMPTY_CHANNEL_DISCONNECT_SECONDS)

    @staticmethod
    def _is_idle(voice_client: Any) -> bool:
        """Tells whether nothing is playing *and* nothing is paused.

        A paused song is still the current one; starting another would replace it and
        leave the paused audio thread running.
        """
        return not (voice_client.is_playing() or voice_client.is_paused())

    def mark_user_stop(self, guild_id: int) -> None:
        """Records that playback is being stopped on purpose (skip, previous, replacement)."""
        self.state_manager.update_state(guild_id, user_stopped=True)

    async def _player_loop(self, ctx: PlaybackContext, song: dict, start_offset: float = 0.0) -> None:
        """Monitors the player and handles song completion.

        Args:
            ctx: The playback context.
            song: The song being played.
            start_offset: Seconds of the song that were already played before this loop
                started (non-zero after a resume).
        """
        guild_id = ctx.guild.id
        session = self._session_ids[guild_id]
        logger.info(f"[{guild_id}] Player loop started for '{song['title']}'.")

        played = float(start_offset)
        state = self.state_manager.get_state(guild_id)
        state.position = played
        # A sped-up or slowed-down effect plays more or less than a second of the song per second.
        speed = get_preset(state.audio_filter).speed
        last_tick = self._clock()
        await asyncio.sleep(2)  # Wait for playback to start

        while self._session_ids[guild_id] == session:
            voice_client = self.get_voice_client(guild_id)
            if not voice_client or not voice_client.is_connected():
                # Discord drops the voice connection now and then and discord.py brings it
                # back within seconds; the song carries on from where it stopped.
                if not await self._wait_for_voice_reconnect(guild_id):
                    logger.warning(f"[{guild_id}] Player loop exiting: voice client disconnected.")
                    stale_client = self.get_voice_client(guild_id)
                    if await self._cleanup_if_gone(guild_id, session, stale_client):
                        return
                last_tick = self._clock()
                continue

            now = self._clock()
            if voice_client.is_paused():
                last_tick = now
                await asyncio.sleep(1)
                continue

            if not voice_client.is_playing():
                logger.info(f"[{guild_id}] Player loop detected song has finished.")
                break

            played += (now - last_tick) * speed
            last_tick = now
            state.position = played
            await asyncio.sleep(1)

        if self._session_ids[guild_id] != session:
            return
        state = self.state_manager.get_state(guild_id)
        # Ensure we are still on the same song before triggering after_play
        if state.current_song and state.current_song['video_id'] == song['video_id']:
            if await self._resume_dropped_stream(ctx, song, played):
                return
            logger.info(f"[{guild_id}] 歌曲 '{song['title']}' 播放完畢，觸發 _handle_after_play。")
            await self._handle_after_play(ctx, song)
        else:
            logger.info(f"[{guild_id}] Player loop for '{song['title']}' exiting without action. (Song might have been skipped).")

    async def _wait_for_voice_reconnect(self, guild_id: int) -> bool:
        """Waits for a dropped voice connection to come back.

        Args:
            guild_id: The guild whose voice connection dropped.

        discord.py keeps the voice client while it retries, including during slow reconnects.

        Returns:
            True when the bot is connected again; False when the voice client disappears
            or the total reconnect timeout expires.
        """
        for waited in range(VOICE_RECONNECT_TIMEOUT_SECONDS):
            if waited >= VOICE_RECONNECT_GRACE_SECONDS and self.get_voice_client(guild_id) is None:
                return False
            await asyncio.sleep(1)
            voice_client = self.get_voice_client(guild_id)
            if voice_client and voice_client.is_connected():
                logger.info(f"[{guild_id}] Voice connection is back; the player loop carries on.")
                return True
        return False

    async def _resume_dropped_stream(self, ctx: PlaybackContext, song: dict, played: float) -> bool:
        """Continues a streamed song from its downloaded file when the stream ended early.

        Args:
            ctx: The playback context.
            song: The song whose player loop saw playback end.
            played: Seconds of the song that were played so far.

        Returns:
            True when playback was resumed (a new player loop owns the song now); False
            when the song really ended, was stopped on purpose, or cannot be resumed.
        """
        guild_id = ctx.guild.id
        state = self.state_manager.get_state(guild_id)
        stopped_on_purpose = state.user_stopped
        self.state_manager.update_state(guild_id, user_stopped=False)

        settings = self.service.streaming
        duration = song.get('duration') or 0
        if stopped_on_purpose or not settings.enabled or not song.get('streaming'):
            return False
        if duration <= 0 or played + settings.drop_tolerance_seconds >= duration:
            return False
        if song.get('resumes', 0) >= settings.max_resumes:
            return False

        song['resumes'] = song.get('resumes', 0) + 1
        logger.warning(f"[{guild_id}] 串流在 {played:.0f}/{duration} 秒中斷，改用下載檔接續播放 '{song['title']}'。")

        file_path = song.get('file_path')
        if not (file_path and await asyncio.to_thread(os.path.exists, file_path)):
            _, error = await self.prefetcher.ensure_downloaded(ctx, song)
            file_path = song.get('file_path')
            if error or not (file_path and await asyncio.to_thread(os.path.exists, file_path)):
                logger.error(f"[{guild_id}] 無法接續播放 '{song['title']}': {error or '找不到下載檔'}")
                return False

        # The listener may have skipped or stopped while the download finished.
        voice_client = self.get_voice_client(guild_id)
        current = state.current_song
        if state.user_stopped or not voice_client or not voice_client.is_connected():
            return False
        if not current or current['video_id'] != song['video_id']:
            return False

        audio_source = self._make_source(guild_id, song, start_offset=played)
        voice_client.play(audio_source)
        song['streaming'] = False
        view = self.ui_manager.get_current_view(guild_id)
        if view:
            view.start_progress_updater(duration, start_position=int(played))
        task = asyncio.get_running_loop().create_task(self._player_loop(ctx, song, played))
        self.state_manager.update_state(guild_id, player_loop_task=task)
        return True


async def setup(bot):
    """Initialize the music cog"""
    cog = YTMusic(bot)
    await cog.setup_hook()  # Initialize async components
    await bot.add_cog(cog)


def _channel_id(holder: Any) -> Optional[int]:
    """The id of ``holder.channel`` (a playback context or voice client), or None when unknown."""
    channel_id = getattr(getattr(holder, 'channel', None), 'id', None)
    return channel_id if isinstance(channel_id, int) else None
