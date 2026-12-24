"""Interaction-free music operations shared by slash commands, buttons and AI tools.

Slash commands answer through an interaction and buttons through a component
interaction, but an AI tool has neither. Everything that actually changes the
player (queueing, pausing, skipping, ...) therefore lives here and only needs a
:class:`PlaybackContext`; each front end only formats the result.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import discord

from addons.logging import get_logger
from addons.settings import MusicAISettings, StreamingSettings, music_config

from .context import PlaybackContext, user_shares_voice_channel
from .filters import is_known as is_known_filter
from .sources import classify_url, extract_youtube_id, fetch_spotify_search_query
from .queue_manager import PlayMode

log = get_logger(source=__name__, server_id="system")

# Every ``reason`` a failed ActionResult can carry; each needs a translation in
# translations/<locale>/system/music/ai_errors.json.
FAILURE_REASONS = (
    "user_not_in_voice",
    "not_in_bot_channel",
    "voice_connect_failed",
    "lookup_failed",
    "queue_full",
    "no_results",
    "nothing_playing",
    "already_paused",
    "not_paused",
    "invalid_mode",
    "invalid_volume",
    "invalid_position",
    "playback_not_started",
    "stopped_meanwhile",
    "already_playing",
    "not_in_queue",
    "dj_only",
    "not_your_song",
    "cannot_seek_live",
    "invalid_seek",
    "invalid_filter",
    "no_history",
    "nothing_to_import",
    "playlist_not_found",
    "playlist_exists",
    "playlist_too_many",
    "playlist_full",
    "playlist_invalid_name",
    "playlist_invalid_position",
    "playlist_no_permission",
    "playlist_invalid_recipient",
    "playlist_empty",
)

# Songs kept in a guild's history (the previous button and /music history).
HISTORY_SIZE = 25

# How long the bot stays in the channel after a request that could not be served.
FAILED_PLAY_DISCONNECT_SECONDS = 60
_SEARCH_CANDIDATES = 3
# Songs queued immediately from a playlist; the rest wait in the playlist buffer.
_PLAYLIST_INITIAL_SLOTS = 5


@dataclass
class ActionResult:
    """Outcome of a music operation.

    Attributes:
        ok: Whether the operation succeeded.
        reason: Machine-readable outcome (``"ok"`` or the failure cause).
        detail: Human-readable explanation.
        data: Extra structured data about the result.
    """

    ok: bool
    reason: str = "ok"
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


def classify_query(query: str) -> str:
    """Classify a play request.

    Args:
        query: What the user typed after ``/play`` (or asked the AI to play).

    Returns:
        ``"playlist"`` for a YouTube playlist link or SoundCloud set, ``"video"`` for any
        other allowed YouTube or SoundCloud link, ``"spotify"`` for a Spotify track link,
        ``"spotify_unsupported"`` for other Spotify links, otherwise ``"search"``.
    """
    sources = music_config.sources
    return classify_url(query, allowed_hosts=sources.allowed_hosts, spotify_enabled=sources.spotify)


def _channel_name(channel: Any) -> str:
    """Returns a voice channel's name for use in messages."""
    return str(getattr(channel, "name", None) or "the voice channel")


def _current_title(cog: Any, guild_id: int) -> Optional[str]:
    """Returns the title of the song that is playing, if any."""
    song = cog.state_manager.get_state(guild_id).current_song
    return song["title"] if song else None


def _fail(reason: str, detail: str) -> ActionResult:
    """Builds a failed result."""
    return ActionResult(ok=False, reason=reason, detail=detail)


class MusicService:
    """Music operations that need no Discord interaction.

    Args:
        cog: The ``YTMusic`` cog providing the queue, state and player internals.
        settings: AI-related music settings.
        streaming: First-song streaming settings.
    """

    def __init__(self, cog: Any, settings: MusicAISettings, streaming: Optional[StreamingSettings] = None) -> None:
        self._cog = cog
        self.settings = settings
        self.streaming = streaming if streaming is not None else StreamingSettings()

    # ------------------------------------------------------------------ helpers
    def _refresh_buttons(self, guild_id: int) -> Optional[Any]:
        """Returns the guild's control view, if one is showing."""
        return self._cog.ui_manager.get_current_view(guild_id)

    @staticmethod
    def listeners(voice_client: Any) -> List[Any]:
        """Returns the people (not bots) in the voice channel the bot is in."""
        channel = getattr(voice_client, "channel", None)
        return [member for member in getattr(channel, "members", None) or [] if not getattr(member, "bot", False)]

    def is_dj(self, ctx: PlaybackContext) -> bool:
        """Tells whether ``ctx.user`` may control the player freely.

        Without a DJ role everyone may. With one, its members may, as well as server
        managers and whoever is alone with the bot (nobody else would be bothered).

        Args:
            ctx: The playback context.
        """
        dj_role_id = self._cog.store.get_settings(ctx.guild.id).dj_role_id
        if dj_role_id is None:
            return True
        user = ctx.user
        permissions = getattr(user, "guild_permissions", None)
        if permissions is not None and (getattr(permissions, "administrator", False) or getattr(permissions, "manage_guild", False)):
            return True
        if any(getattr(role, "id", None) == dj_role_id for role in getattr(user, "roles", None) or ()):
            return True
        others = [member for member in self.listeners(ctx.guild.voice_client) if member.id != user.id]
        return not others and ctx.guild.voice_client is not None

    def check_control(
        self, ctx: PlaybackContext, *, require_connection: bool = True, permission: str = "dj"
    ) -> Optional[ActionResult]:
        """Checks that ``ctx.user`` may control the player.

        Args:
            ctx: The playback context.
            require_connection: Whether a missing voice connection is a failure
                (``True``) or means there is nothing to protect (``False``).
            permission: ``"dj"`` for changes that affect everyone (see ``is_dj``) or
                ``"listener"`` when sharing the bot's voice channel is enough.

        Returns:
            A failed result when control is not allowed, otherwise ``None``.
        """
        voice_client = ctx.guild.voice_client
        if voice_client is None:
            if require_connection:
                return _fail("nothing_playing", "The bot is not connected to a voice channel.")
        elif not user_shares_voice_channel(ctx.user, voice_client):
            return _fail(
                "not_in_bot_channel",
                f"Nothing was changed: the requester is not in the voice channel '{_channel_name(voice_client.channel)}' "
                "where the bot is playing.",
            )
        if permission == "dj" and not self.is_dj(ctx):
            return _fail("dj_only", "Nothing was changed: only DJs may do this on this server.")
        return None

    _check_control = check_control

    async def _ensure_voice(self, ctx: PlaybackContext) -> Optional[ActionResult]:
        """Joins the user's voice channel when needed and checks they share it.

        Returns:
            A failed result when the user cannot be served, otherwise ``None``.
        """
        voice_state = getattr(ctx.user, "voice", None)
        if voice_state is None or voice_state.channel is None:
            return _fail("user_not_in_voice", "Nothing was played: the requester is not in a voice channel.")

        voice_client = ctx.guild.voice_client
        if voice_client is None:
            try:
                await self._cog.connect_voice(ctx.guild, voice_state.channel)
            except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
                log.error("Failed to join voice channel in guild %s", ctx.guild.id, exc_info=True)
                return _fail("voice_connect_failed", "The bot could not join the voice channel.")
            voice_client = ctx.guild.voice_client
            if voice_client is None:
                return _fail("voice_connect_failed", "The bot could not join the voice channel.")

        if voice_client.channel == voice_state.channel:
            return None

        if (self._cog._is_busy(ctx.guild.id, voice_client)
                or self._cog._pending_requests[ctx.guild.id] > 1):
            return _fail(
                "not_in_bot_channel",
                f"Nothing was played: the bot is already playing in the voice channel "
                f"'{_channel_name(voice_client.channel)}' and the requester is not in it.",
            )
        try:
            await voice_client.move_to(voice_state.channel)
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
            log.error("Failed to move to the requester's channel in guild %s", ctx.guild.id, exc_info=True)
            return _fail("voice_connect_failed", "The bot could not move to the requester's voice channel.")
        return None

    async def _keep_connected(self, ctx: PlaybackContext) -> None:
        """Cancels the queue-end idle disconnect: a request is being served right now.

        A paused player keeps its own idle timer.
        """
        voice_client = ctx.guild.voice_client
        if voice_client is not None and not voice_client.is_paused():
            await self._cog._cancel_disconnect_timer(ctx.guild.id)

    def _left_meanwhile(self, guild_id: int, session: int) -> Optional[ActionResult]:
        """Refuses a song whose player was stopped while it was being looked up."""
        if self._cog._session_ids[guild_id] == session:
            return None
        return _fail("stopped_meanwhile", "The player was stopped while the song was being prepared.")

    async def enqueue_video(
        self, ctx: PlaybackContext, url: str, play_next: bool = False
    ) -> Tuple[Optional[dict], Optional[ActionResult]]:
        """Resolves one video URL and queues it as a request (``play_next`` cuts in).

        Returns:
            ``(video_info, None)`` on success, otherwise ``(None, failure)``.
        """
        cog = self._cog
        guild_id = ctx.guild.id
        session = cog._session_ids[guild_id]
        await self._keep_connected(ctx)
        _, folder = cog._get_guild_folder(guild_id)
        voice_client = ctx.guild.voice_client
        nothing_playing = voice_client is None or not (voice_client.is_playing() or voice_client.is_paused())
        if cog.queue_manager.get_queue(guild_id).qsize() == 0:
            video_info = None
            error = None
            if self.streaming.enabled and nothing_playing:
                # Start from the stream URL: the download continues in the background while it plays.
                video_info, error = await cog.youtube.resolve_stream(url, ctx)
            if video_info is None and error is None:
                stopped = self._left_meanwhile(guild_id, session)
                if stopped:
                    return None, stopped
                video_info, error = await cog.youtube.download_audio(url, folder, ctx)
        else:
            video_info, error = await cog.youtube.get_video_info_without_download(url, ctx)
        stopped = self._left_meanwhile(guild_id, session)
        if stopped:
            if video_info is not None:
                await self._discard_files(guild_id, [video_info])
            return None, stopped
        if error or video_info is None:
            return None, _fail("lookup_failed", str(error or "No video information was returned."))

        video_info["added_by"] = ctx.user.id
        # Permissions may change while metadata is being fetched.
        play_next = play_next and self.is_dj(ctx)
        if not await cog.queue_manager.enqueue_request(guild_id, video_info, play_next=play_next):
            await self._discard_files(guild_id, [video_info])
            return None, _fail("queue_full", "The queue is full.")
        return video_info, None

    async def enqueue_playlist(self, ctx: PlaybackContext, url: str) -> Tuple[Optional[List[dict]], int, Optional[ActionResult]]:
        """Resolves a playlist, queues the first songs and buffers the rest.

        Returns:
            ``(added_songs, total, None)`` on success, otherwise ``(None, 0, failure)``.
        """
        cog = self._cog
        guild_id = ctx.guild.id
        session = cog._session_ids[guild_id]
        await self._keep_connected(ctx)
        _, folder = cog._get_guild_folder(guild_id)
        video_infos, error = await cog.youtube.download_playlist(url, folder, ctx)
        stopped = self._left_meanwhile(guild_id, session)
        if stopped:
            await self._discard_files(guild_id, video_infos or [])
            return None, 0, stopped
        if error or not video_infos:
            return None, 0, _fail("lookup_failed", str(error or "The playlist is empty."))
        if cog.queue_manager.is_shuffle_enabled(guild_id):
            # The video the link points at still starts; the rest of the list is shuffled.
            keep = 1 if video_infos[0].get("video_id") == extract_youtube_id(url) else 0
            video_infos = video_infos[:keep] + cog.queue_manager.shuffled(video_infos[keep:])

        queue_size = cog.queue_manager.get_queue(guild_id).qsize()
        slots = max(0, min(_PLAYLIST_INITIAL_SLOTS - queue_size, len(video_infos)))
        added = video_infos[:slots]
        for info in added:
            info["added_by"] = ctx.user.id
            await cog.queue_manager.add_to_queue(guild_id, info)
        remaining = video_infos[slots:]
        for info in remaining:
            info["added_by"] = ctx.user.id
        total = len(added)
        if remaining:
            buffered = cog.queue_manager.extend_playlist(guild_id, remaining)
            total += buffered
            await self._discard_files(guild_id, remaining[buffered:])
        if not total:
            return None, 0, _fail("queue_full", "The queue is full.")
        return added, total, None

    # --------------------------------------------------------------------- play
    async def play(self, ctx: PlaybackContext, query: str, play_next: bool = False) -> ActionResult:
        """Queues a song, playlist or search result and starts playback if idle.

        Args:
            ctx: The playback context (the user must be in a voice channel).
            query: A YouTube URL, a playlist URL or search keywords.
            play_next: Cut in: play a single song right after the current one instead of
                after the earlier requests.

        Returns:
            The outcome; on success ``data`` holds the queued song(s).
        """
        async with self._cog.serving_request(ctx.guild):
            problem = await self._ensure_voice(ctx)
            if problem:
                return problem
            await self._keep_connected(ctx)

            result = await self._queue_and_start(ctx, query, play_next)
            if not result.ok:
                await self._leave_soon_if_idle(ctx)
            return result

    async def _leave_soon_if_idle(self, ctx: PlaybackContext) -> None:
        """Starts a short idle timer when a request failed and left the bot with nothing to do."""
        voice_client = ctx.guild.voice_client
        queue_manager = self._cog.queue_manager
        if (voice_client is not None and voice_client.is_connected() and self._cog._is_idle(voice_client)
                and queue_manager.is_queue_empty(ctx.guild.id)):
            await self._cog._start_disconnect_timer(ctx.guild.id, FAILED_PLAY_DISCONNECT_SECONDS)

    async def resolve_query(self, query: str) -> Tuple[str, Optional[ActionResult]]:
        """Turns a Spotify link into search text; every other query is returned unchanged.

        Args:
            query: What the user typed or asked the AI to play.

        Returns:
            ``(query, None)``, or ``("", failure)`` when a Spotify link cannot be used.
        """
        kind = classify_query(query)
        if kind == "spotify_unsupported":
            return "", _fail("lookup_failed", "Only Spotify track links are supported, not albums or playlists.")
        if kind != "spotify":
            return query, None
        found = await fetch_spotify_search_query(query.strip(), timeout=music_config.sources.spotify_timeout_seconds)
        if found is None:
            return "", _fail("lookup_failed", "Could not read that Spotify link.")
        return found, None

    async def _queue_and_start(self, ctx: PlaybackContext, query: str, play_next: bool = False) -> ActionResult:
        """Queues what ``query`` names and starts playback when nothing is playing."""
        session = self._cog._session_ids[ctx.guild.id]
        query, problem = await self.resolve_query(query)
        stopped = self._left_meanwhile(ctx.guild.id, session)
        if stopped:
            return stopped
        if problem:
            return problem
        kind = classify_query(query)
        data: Dict[str, Any]
        info: Dict[str, Any] = {}
        if kind == "playlist":
            added, total, failure = await self.enqueue_playlist(ctx, query.strip())
            if failure:
                return failure
            data = {"kind": "playlist", "added": len(added or []), "total": total,
                    "buffered": total - len(added or []),
                    "titles": [info["title"] for info in added or []]}
        else:
            queued, failure = await self._queue_video_or_search(ctx, query, kind, play_next)
            if failure or queued is None:
                return failure or _fail("lookup_failed", "Nothing could be queued.")
            info = queued
            data = {"kind": "video", "title": info["title"], "url": info.get("url"),
                    "duration": info.get("duration", 0)}

        voice_client = ctx.guild.voice_client
        if voice_client is None:
            # The idle timer (or a disconnect) removed the bot while the song was being prepared.
            self._cog.queue_manager.clear_queue(ctx.guild.id)
            return _fail("voice_connect_failed", "The bot left the voice channel while the song was being prepared.")
        data["channel"] = _channel_name(voice_client.channel)
        if voice_client.is_playing() or voice_client.is_paused():
            self._cog.prefetcher.schedule(ctx)
            data["started"] = False
            data["current"] = _current_title(self._cog, ctx.guild.id)
            if data["kind"] == "video":
                data["position"] = self._queue_position(ctx.guild.id, info.get("video_id"))
            return ActionResult(ok=True, detail="Queued behind the current song.", data=data)

        await self._cog.play_next(ctx)
        started = await self._wait_until_playing(voice_client)
        if not started and self.settings.start_confirm_timeout_seconds > 0:
            return _fail("playback_not_started", "The song was queued but playback did not start.")
        playing_id = self._playing_video_id(ctx)
        position = self._queue_position(ctx.guild.id, info.get("video_id")) if data["kind"] == "video" else None
        if position is not None and playing_id not in (None, info.get("video_id")):
            # Someone else's song started first; this one waits its turn.
            data.update(started=False, current=_current_title(self._cog, ctx.guild.id), position=position)
            return ActionResult(ok=True, detail="Queued behind the current song.", data=data)
        data["started"] = started
        return ActionResult(ok=True, detail="Playing." if started else "Queued.", data=data)

    def _playing_video_id(self, ctx: PlaybackContext) -> Optional[str]:
        """Returns the video ID of the song that is playing (or paused) right now, if any."""
        voice_client = ctx.guild.voice_client
        if voice_client is None or not (voice_client.is_playing() or voice_client.is_paused()):
            return None
        song = self._cog.state_manager.get_state(ctx.guild.id).current_song
        return song.get("video_id") if song else None

    @staticmethod
    def _already_playing(title: Optional[str]) -> ActionResult:
        """Builds the refusal for a request for the song that is playing."""
        name = f"'{title}'" if title else "That song"
        return _fail("already_playing", f"{name} is already playing, so it was not queued again.")

    def _queue_position(self, guild_id: int, video_id: Optional[str]) -> Optional[int]:
        """Returns the one-based queue position of ``video_id``, if it is queued."""
        snapshot = self._cog.queue_manager.get_queue_snapshot(guild_id)
        return next((index for index, song in enumerate(snapshot, 1) if song.get("video_id") == video_id), None)

    async def _wait_until_playing(self, voice_client: Any) -> bool:
        """Waits up to the configured time for the player to report that it plays.

        Returns:
            Whether the voice client is playing (or paused) when the wait ends.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.start_confirm_timeout_seconds
        while True:
            if voice_client.is_playing() or voice_client.is_paused():
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def _queue_video_or_search(
        self, ctx: PlaybackContext, query: str, kind: str, play_next: bool = False
    ) -> Tuple[Optional[dict], Optional[ActionResult]]:
        """Queues a single video URL, or the first search result that can be queued."""
        playing_id = self._playing_video_id(ctx)
        if kind == "video":
            if playing_id is not None and extract_youtube_id(query) == playing_id:
                return None, self._already_playing(_current_title(self._cog, ctx.guild.id))
            return await self.enqueue_video(ctx, query.strip(), play_next)

        session = self._cog._session_ids[ctx.guild.id]
        results = await self._cog.youtube.search_videos(query, max_results=5)
        stopped = self._left_meanwhile(ctx.guild.id, session)
        if stopped:
            return None, stopped
        if not results:
            return None, _fail("no_results", f"No results found for {query!r}.")
        # A search often ranks the song that is playing first; queueing it would play it twice.
        if playing_id is not None:
            others = [r for r in results if r.get("video_id") != playing_id]
            if not others:
                return None, self._already_playing(_current_title(self._cog, ctx.guild.id))
            results = others
        # The search already reports each duration (0 means unknown, e.g. a live stream), so
        # videos over the limit are dropped here instead of costing a yt-dlp probe each.
        time_limit = self._cog.youtube.time_limit
        playable = [r for r in results if not r.get("duration") or r["duration"] <= time_limit]
        if not playable:
            return None, _fail(
                "no_results",
                f"Every result for {query!r} is longer than the {time_limit // 60} minutes limit.",
            )
        failure: Optional[ActionResult] = None
        for candidate in playable[:_SEARCH_CANDIDATES]:
            info, failure = await self.enqueue_video(ctx, candidate["url"], play_next)
            if info is not None:
                return info, None
            if failure is not None and failure.reason in ("queue_full", "stopped_meanwhile"):
                break
        return None, failure

    # ----------------------------------------------------------------- controls
    async def skip(self, ctx: PlaybackContext, *, refresh_buttons: bool = True) -> ActionResult:
        """Skips the current song.

        Args:
            ctx: The playback context.
            refresh_buttons: Whether to refresh the player buttons afterwards.
        """
        denied = self._check_control(ctx, permission="listener")
        if denied:
            return denied
        voice_client = ctx.guild.voice_client
        if not (voice_client.is_playing() or voice_client.is_paused()):
            return _fail("nothing_playing", "Nothing is playing.")

        guild_id = ctx.guild.id
        state = self._cog.state_manager.get_state(guild_id)
        vote = self._vote_skip(ctx, state)
        if vote is not None:
            return vote
        skipped = state.current_song["title"] if state.current_song else None
        queued = self.queue_titles(guild_id)
        upcoming = queued[0] if queued else None
        view = self._refresh_buttons(guild_id)
        if view:
            view.stop_progress_updater()
        self._cog.mark_user_stop(guild_id)
        self._cog.state_manager.update_state(guild_id, force_next=True)
        self._record_quick_skip(guild_id, state)
        voice_client.stop()
        if view and refresh_buttons:
            await view.update_button_state()
        if state.autoplay:
            asyncio.create_task(self._cog._trigger_autoplay(ctx, guild_id))
        more_coming = self._cog.queue_manager.has_playlist_songs(guild_id) or state.autoplay
        return ActionResult(ok=True, detail="Skipped.", data={"skipped": skipped, "next": upcoming, "more_coming": more_coming})

    def _vote_skip(self, ctx: PlaybackContext, state: Any) -> Optional[ActionResult]:
        """Counts a skip vote from someone who may not skip on their own.

        DJs and whoever requested the current song skip right away.

        Returns:
            The vote's result while too few listeners voted, or ``None`` to skip now.
        """
        song = state.current_song or {}
        if self.is_dj(ctx) or song.get("added_by") == ctx.user.id:
            return None
        state.skip_votes.add(ctx.user.id)
        listener_ids = {member.id for member in self.listeners(ctx.guild.voice_client)}
        votes = len(state.skip_votes & listener_ids) if listener_ids else len(state.skip_votes)
        ratio = self._cog.store.get_settings(ctx.guild.id).vote_ratio
        required = max(1, math.ceil(len(listener_ids) * ratio))
        if votes >= required:
            return None
        return ActionResult(
            ok=True, reason="voted", detail=f"Vote counted ({votes}/{required}); the song plays on until enough listeners vote.",
            data={"voted": True, "votes": votes, "required": required, "title": song.get("title")},
        )

    def _record_quick_skip(self, guild_id: int, state: Any) -> None:
        """Logs the skip, and counts a recommendation skipped right away against its author."""
        song = state.current_song
        if song and song.get("play_event_id") is not None:
            self._cog._taste_store.mark_play_skipped(song["play_event_id"], self._cog._clock() - state.song_started_at)
        if not song or song.get("added_by") != self._cog.bot.user.id or not song.get("author"):
            return
        played = self._cog._clock() - state.song_started_at
        if played <= music_config.autoplay.skip_penalty_window_seconds:
            self._cog.taste_for(guild_id).record_skip(song["author"])

    async def pause(self, ctx: PlaybackContext, *, refresh_buttons: bool = True) -> ActionResult:
        """Pauses playback and starts the idle-disconnect timer."""
        denied = self._check_control(ctx)
        if denied:
            return denied
        voice_client = ctx.guild.voice_client
        if voice_client.is_paused():
            return _fail("already_paused", "Playback is already paused.")
        if not voice_client.is_playing():
            return _fail("nothing_playing", "Nothing is playing.")

        voice_client.pause()
        self._cog.state_manager.update_state(ctx.guild.id, auto_paused=False)
        await self._cog._start_disconnect_timer(ctx.guild.id)
        view = self._refresh_buttons(ctx.guild.id)
        if view and refresh_buttons:
            await view.update_button_state()
        return ActionResult(ok=True, detail="Paused.", data={"title": _current_title(self._cog, ctx.guild.id)})

    async def resume(self, ctx: PlaybackContext, *, refresh_buttons: bool = True) -> ActionResult:
        """Resumes paused playback."""
        denied = self._check_control(ctx)
        if denied:
            return denied
        voice_client = ctx.guild.voice_client
        if not voice_client.is_paused():
            if voice_client.is_playing():
                return _fail("not_paused", "Playback is not paused.")
            return _fail("nothing_playing", "Nothing is playing.")

        voice_client.resume()
        self._cog.state_manager.update_state(ctx.guild.id, auto_paused=False)
        await self._cog._cancel_disconnect_timer(ctx.guild.id)
        view = self._refresh_buttons(ctx.guild.id)
        if view and refresh_buttons:
            await view.update_button_state()
        return ActionResult(ok=True, detail="Resumed.", data={"title": _current_title(self._cog, ctx.guild.id)})

    async def stop(self, ctx: PlaybackContext) -> ActionResult:
        """Stops playback, clears the queue and leaves the voice channel."""
        denied = self._check_control(ctx)
        if denied:
            return denied
        guild_id = ctx.guild.id
        cleared = len(self.queue_titles(guild_id))
        await self._cog._cancel_disconnect_timer(guild_id)
        await self._cog._cleanup_voice_session(guild_id)
        return ActionResult(ok=True, detail="Stopped and disconnected.", data={"cleared": cleared})

    async def set_mode(self, ctx: PlaybackContext, mode: str) -> ActionResult:
        """Sets the loop mode (``no_loop``, ``loop_queue`` or ``loop_single``)."""
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        try:
            play_mode = PlayMode(mode)
        except ValueError:
            valid = ", ".join(item.value for item in PlayMode)
            return _fail("invalid_mode", f"Unknown mode {mode!r}; use one of: {valid}.")
        self._cog.queue_manager.set_play_mode(ctx.guild.id, play_mode)
        view = self._refresh_buttons(ctx.guild.id)
        if view:
            await view.update_button_state()
        return ActionResult(ok=True, detail=f"Mode set to {play_mode.value}.", data={"mode": play_mode.value})

    async def set_shuffle(self, ctx: PlaybackContext, enabled: bool) -> ActionResult:
        """Turns shuffle on or off."""
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        queue_manager = self._cog.queue_manager
        if queue_manager.is_shuffle_enabled(ctx.guild.id) != enabled:
            queue_manager.toggle_shuffle(ctx.guild.id)
        view = self._refresh_buttons(ctx.guild.id)
        if view:
            await view.update_button_state()
        return ActionResult(ok=True, detail=f"Shuffle {'on' if enabled else 'off'}.", data={"shuffle": enabled})

    async def set_autoplay(self, ctx: PlaybackContext, enabled: bool) -> ActionResult:
        """Turns autoplay (the bot queues recommended songs when the queue runs out) on or off.

        This is separate from the loop mode, which only repeats songs already queued.

        Args:
            ctx: The playback context.
            enabled: Whether recommendations are wanted.
        """
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        self._cog.state_manager.update_state(ctx.guild.id, autoplay=enabled)
        view = self._refresh_buttons(ctx.guild.id)
        if view:
            await view.update_button_state()
        if enabled:
            self._cog.start_autoplay_if_needed(ctx, ctx.guild.id)
        return ActionResult(ok=True, detail=f"Autoplay {'on' if enabled else 'off'}.", data={"autoplay": enabled})

    async def set_volume(self, ctx: PlaybackContext, percent: int) -> ActionResult:
        """Sets the playback volume of the guild.

        Args:
            ctx: The playback context.
            percent: Volume from 0 to 100.
        """
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        if not 0 <= percent <= 100:
            return _fail("invalid_volume", "Volume must be between 0 and 100.")
        volume = percent / 100
        # A volume chosen before the first song is kept instead of the server's default.
        self._cog.state_manager.update_state(ctx.guild.id, volume=volume, session_started=True)
        source = getattr(ctx.guild.voice_client, "source", None)
        if source is not None and hasattr(source, "volume"):
            source.volume = volume
        return ActionResult(ok=True, detail=f"Volume set to {percent}%.", data={"volume": percent})

    async def _discard_files(self, guild_id: int, songs: List[Dict[str, Any]]) -> None:
        """Deletes the downloaded files of songs that left the queue.

        The file of the song that is playing right now is never touched.
        """
        state = self._cog.state_manager.get_state(guild_id)
        queue = self._cog.queue_manager
        retained = [state.current_song, state.preparing, *queue.get_queue_snapshot(guild_id),
                    *queue.guild_playlists.get(guild_id, []), *queue.guild_finished.get(guild_id, [])]
        retained_paths = {song.get("file_path") for song in retained if song}
        for song in songs:
            path = song.get("file_path")
            if path and path not in retained_paths:
                await self._cog.audio_manager.delete_file(guild_id, path)

    async def remove_from_queue(self, ctx: PlaybackContext, position: int) -> ActionResult:
        """Removes one song from the queue.

        Args:
            ctx: The playback context.
            position: One-based position in the queue (1 is the next song).
        """
        denied = self._check_control(ctx, require_connection=False, permission="listener")
        if denied:
            return denied
        guild_id = ctx.guild.id
        snapshot = self._cog.queue_manager.get_queue_snapshot(guild_id)
        if 1 <= position <= len(snapshot) and snapshot[position - 1].get("added_by") != ctx.user.id and not self.is_dj(ctx):
            return _fail("not_your_song", "Only DJs may remove songs that someone else requested.")
        removed = self._cog.queue_manager.remove_at(guild_id, position - 1) if position >= 1 else None
        if removed is None:
            size = len(self._cog.queue_manager.get_queue_snapshot(guild_id))
            return _fail("invalid_position", f"Position must be between 1 and {size}.")
        await self._cog.prefetcher.cancel_song(guild_id, removed.get("video_id"))
        await self._discard_files(guild_id, [removed])
        return ActionResult(ok=True, detail="Removed.", data={"title": removed["title"], "position": position})

    def _queued_index(self, guild_id: int, video_id: str) -> Optional[int]:
        """Returns the zero-based queue position of ``video_id``, if it is still queued."""
        snapshot = self._cog.queue_manager.get_queue_snapshot(guild_id)
        return next((index for index, song in enumerate(snapshot) if song.get("video_id") == video_id), None)

    async def play_queued_next(self, ctx: PlaybackContext, video_id: str) -> ActionResult:
        """Moves a queued song to the front so it plays right after the current one.

        Args:
            ctx: The playback context (the user must share the bot's voice channel).
            video_id: The song, as listed in the player's menu.

        Returns:
            The outcome; on success ``data`` holds the song's title.
        """
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        guild_id = ctx.guild.id
        index = self._queued_index(guild_id, video_id)
        song = self._cog.queue_manager.move_to_front(guild_id, index) if index is not None else None
        if song is None:
            return _fail("not_in_queue", "That song is no longer in the queue.")
        self._cog.prefetcher.schedule(ctx)
        return ActionResult(ok=True, detail="It plays next.", data={"title": song["title"]})

    async def remove_queued(self, ctx: PlaybackContext, video_id: str) -> ActionResult:
        """Removes a queued song chosen by its video ID (positions shift as songs play).

        Args:
            ctx: The playback context (the user must share the bot's voice channel).
            video_id: The song, as listed in the player's menu.

        Returns:
            The outcome; on success ``data`` holds the song's title.
        """
        denied = self._check_control(ctx, require_connection=False, permission="listener")
        if denied:
            return denied
        index = self._queued_index(ctx.guild.id, video_id)
        if index is None:
            return _fail("not_in_queue", "That song is no longer in the queue.")
        return await self.remove_from_queue(ctx, index + 1)

    async def clear_queue(self, ctx: PlaybackContext) -> ActionResult:
        """Empties the queue (and the buffered playlist) without touching the current song."""
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        guild_id = ctx.guild.id
        queue_manager = self._cog.queue_manager
        removed = queue_manager.get_queue_snapshot(guild_id)
        queue_manager.clear_queue(guild_id)
        queue_manager.set_playlist(guild_id, [])
        await self._cog.prefetcher.cancel(guild_id, keep_current=True)
        await self._discard_files(guild_id, removed)
        return ActionResult(ok=True, detail="Queue cleared.", data={"removed": len(removed)})

    # ------------------------------------------------------- position & effects
    def _playing_song(self, ctx: PlaybackContext) -> Optional[Dict[str, Any]]:
        """Returns the song that is playing or paused, or ``None``."""
        voice_client = ctx.guild.voice_client
        if voice_client is None or not (voice_client.is_playing() or voice_client.is_paused()):
            return None
        return self._cog.state_manager.get_state(ctx.guild.id).current_song

    async def seek(self, ctx: PlaybackContext, seconds: float, *, relative: bool = False) -> ActionResult:
        """Jumps to a point of the current song.

        Args:
            ctx: The playback context.
            seconds: The target in seconds, or the jump (negative goes back) when ``relative``.
            relative: Whether ``seconds`` is counted from the current position.

        Returns:
            The outcome; on success ``data`` holds ``position``, ``duration`` and ``title``.
        """
        denied = self._check_control(ctx)
        if denied:
            return denied
        song = self._playing_song(ctx)
        if song is None:
            return _fail("nothing_playing", "Nothing is playing.")
        if song.get("is_live"):
            return _fail("cannot_seek_live", "A live stream cannot be rewound or fast-forwarded.")
        state = self._cog.state_manager.get_state(ctx.guild.id)
        duration = float(song.get("duration") or 0)
        target = max(0.0, (state.position + seconds) if relative else float(seconds))
        if duration and target >= duration:
            return _fail("invalid_seek", f"The song is only {int(duration)} seconds long.")
        if not await self._cog.restart_current(ctx.guild.id, target):
            return _fail("nothing_playing", "Nothing is playing.")
        return ActionResult(ok=True, detail=f"Jumped to {int(target)} s.",
                            data={"position": target, "duration": duration, "title": song.get("title")})

    async def set_filter(self, ctx: PlaybackContext, name: str) -> ActionResult:
        """Applies an audio effect to the current song and the ones after it.

        Args:
            ctx: The playback context.
            name: A preset name from filters.py (``"off"`` removes the effect).
        """
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        if not is_known_filter(name):
            return _fail("invalid_filter", f"Unknown effect {name!r}.")
        state = self._cog.state_manager.get_state(ctx.guild.id)
        state.audio_filter = name
        if self._playing_song(ctx) is not None:
            await self._cog.restart_current(ctx.guild.id, state.position)
        view = self._refresh_buttons(ctx.guild.id)
        if view:
            await view.update_button_state()
        return ActionResult(ok=True, detail=f"Effect set to {name}.", data={"filter": name})

    async def previous(self, ctx: PlaybackContext) -> ActionResult:
        """Goes back to the song played before the current one.

        With no earlier song the current one starts over. The song being left plays
        again right after the previous one.

        Returns:
            The outcome; ``data`` holds ``title`` and ``replayed`` (started over instead).
        """
        denied = self._check_control(ctx)
        if denied:
            return denied
        song = self._playing_song(ctx)
        if song is None:
            return _fail("nothing_playing", "Nothing is playing.")
        guild_id = ctx.guild.id
        state = self._cog.state_manager.get_state(guild_id)
        if not state.history:
            result = await self.seek(ctx, 0)
            result.data["replayed"] = True
            return result

        earlier = dict(state.history.pop())
        queue_manager = self._cog.queue_manager
        if (queue_manager.get_play_mode(guild_id) == PlayMode.LOOP_QUEUE
                and earlier.get("video_id") == song.get("video_id")):
            result = await self.seek(ctx, 0)
            result.data["replayed"] = True
            return result
        queue = queue_manager.get_queue(guild_id)
        # In loop-queue mode the song being left goes back into the loop by itself.
        if queue_manager.get_play_mode(guild_id) != PlayMode.LOOP_QUEUE:
            queue._queue.appendleft(song)
        else:
            # The earlier song already waits for its next turn in the loop: move it, don't add a copy.
            finished = queue_manager.guild_finished.get(guild_id, [])
            for waiting in (queue._queue, finished):
                for entry in [item for item in waiting if item.get("video_id") == earlier.get("video_id")]:
                    waiting.remove(entry)
        earlier["added_by"] = earlier.get("added_by", ctx.user.id)
        queue._queue.appendleft(earlier)
        state.going_back = True
        view = self._refresh_buttons(guild_id)
        if view:
            view.stop_progress_updater()
        self._cog.mark_user_stop(guild_id)
        self._cog.state_manager.update_state(guild_id, force_next=True)
        ctx.guild.voice_client.stop()
        return ActionResult(ok=True, detail=f"Went back to '{earlier.get('title')}'.",
                            data={"title": earlier.get("title"), "replayed": False})

    def history(self, guild_id: int) -> List[Dict[str, Any]]:
        """Returns the songs played in this session, most recent first."""
        return list(reversed(self._cog.state_manager.get_state(guild_id).history))

    # -------------------------------------------------------------- queue edits
    async def move(self, ctx: PlaybackContext, source: int, target: int) -> ActionResult:
        """Moves a queued song from one one-based position to another."""
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        song = self._cog.queue_manager.move_item(ctx.guild.id, source - 1, target - 1)
        if song is None:
            size = len(self._cog.queue_manager.get_queue_snapshot(ctx.guild.id))
            return _fail("invalid_position", f"Positions must be between 1 and {size}.")
        self._cog.prefetcher.schedule(ctx)
        return ActionResult(ok=True, detail="Moved.", data={"title": song["title"], "position": target})

    async def swap(self, ctx: PlaybackContext, first: int, second: int) -> ActionResult:
        """Swaps two queued songs (one-based positions)."""
        denied = self._check_control(ctx, require_connection=False)
        if denied:
            return denied
        pair = self._cog.queue_manager.swap_items(ctx.guild.id, first - 1, second - 1)
        if pair is None:
            size = len(self._cog.queue_manager.get_queue_snapshot(ctx.guild.id))
            return _fail("invalid_position", f"Positions must be between 1 and {size}.")
        self._cog.prefetcher.schedule(ctx)
        return ActionResult(ok=True, detail="Swapped.",
                            data={"first": pair[0]["title"], "second": pair[1]["title"]})

    def upcoming_tracks(self, guild_id: int) -> List[Dict[str, Any]]:
        """Returns the current song, the queue and the buffered playlist songs, in play order."""
        cog = self._cog
        current = cog.state_manager.get_state(guild_id).current_song
        songs = ([current] if current else []) + cog.queue_manager.get_queue_snapshot(guild_id)
        return songs + list(cog.queue_manager.guild_playlists.get(guild_id, []))

    @staticmethod
    def song_from_track(track: Dict[str, Any], ctx: PlaybackContext) -> Dict[str, Any]:
        """Turns a saved track into a queue entry requested by ``ctx.user``.

        The song is downloaded when its turn comes, like a buffered playlist song.
        """
        url = track["url"]
        return {
            "url": url,
            "title": track.get("title") or url,
            "duration": track.get("duration") or 0,
            "video_id": track.get("video_id") or extract_youtube_id(url) or url,
            "author": track.get("author") or "",
            "views": 0,
            "requester": ctx.user,
            "user_avatar": ctx.user.display_avatar.url,
            "file_path": None,
            "is_live": False,
            "added_by": ctx.user.id,
        }

    async def play_tracks(self, ctx: PlaybackContext, tracks: List[Dict[str, Any]], *, shuffle: bool = False) -> ActionResult:
        """Queues saved tracks (a playlist or an imported queue) and starts playback if idle.

        The first songs go into the queue and the rest wait in the playlist buffer, like
        a YouTube playlist.

        Args:
            ctx: The playback context (the user must be in a voice channel).
            tracks: Saved tracks (``url``, ``title``, ...).
            shuffle: Whether to shuffle them first.

        Returns:
            The outcome; ``data`` holds ``added`` (queued now), ``total`` and ``started``.
        """
        # Saved lists are user content: only links to the allowed hosts are opened.
        tracks = [track for track in tracks if classify_query(str(track.get("url") or "")) == "video"]
        if not tracks:
            return _fail("nothing_to_import", "There are no songs to play.")
        async with self._cog.serving_request(ctx.guild):
            problem = await self._ensure_voice(ctx)
            if problem:
                return problem
            await self._keep_connected(ctx)
            cog = self._cog
            guild_id = ctx.guild.id
            songs = [self.song_from_track(track, ctx) for track in tracks]
            if shuffle or cog.queue_manager.is_shuffle_enabled(guild_id):
                songs = cog.queue_manager.shuffled(songs)
            queue_size = cog.queue_manager.get_queue(guild_id).qsize()
            slots = max(0, min(_PLAYLIST_INITIAL_SLOTS - queue_size, len(songs)))
            for song in songs[:slots]:
                await cog.queue_manager.add_to_queue(guild_id, song)
            total = slots
            if songs[slots:]:
                total += cog.queue_manager.extend_playlist(guild_id, songs[slots:])
            if not total:
                return _fail("queue_full", "The queue is full.")

            data: Dict[str, Any] = {"added": slots, "total": total, "started": False}
            voice_client = ctx.guild.voice_client
            if voice_client is not None and cog._is_idle(voice_client):
                await cog.play_next(ctx)
                data["started"] = True
            else:
                cog.prefetcher.schedule(ctx)
            return ActionResult(ok=True, detail=f"Queued {total} songs.", data=data)

    # ------------------------------------------------------------------- queries
    def queue_titles(self, guild_id: int) -> List[str]:
        """Returns the titles waiting in the queue, in play order."""
        return [song["title"] for song in self._cog.queue_manager.get_queue_snapshot(guild_id)]

    @staticmethod
    def _describe(song: Dict[str, Any]) -> Dict[str, Any]:
        """Reduces a song entry to the fields worth showing."""
        return {
            "title": song.get("title"),
            "author": song.get("author"),
            "duration": song.get("duration", 0),
            "url": song.get("url"),
        }

    def status(self, guild_id: int) -> Dict[str, Any]:
        """Describes the player of a guild.

        Returns:
            A dict with ``state`` (``idle``/``playing``/``paused``),
            ``current``, ``queue``, ``mode``, ``shuffle``, ``autoplay`` and ``volume``.
        """
        cog = self._cog
        voice_client = cog.get_voice_client(guild_id)
        state = cog.state_manager.get_state(guild_id)
        if voice_client is None or not voice_client.is_connected():
            # Being connected is an implementation detail (play_music joins the
            # requester's channel itself); for everyone else it simply means idle.
            player_state = "idle"
        elif voice_client.is_paused():
            player_state = "paused"
        elif voice_client.is_playing():
            player_state = "playing"
        else:
            player_state = "idle"
        return {
            "state": player_state,
            "current": self._describe(state.current_song) if state.current_song else None,
            "queue": [self._describe(song) for song in cog.queue_manager.get_queue_snapshot(guild_id)],
            "mode": cog.queue_manager.get_play_mode(guild_id).value,
            "shuffle": cog.queue_manager.is_shuffle_enabled(guild_id),
            "autoplay": state.autoplay,
            "volume": round(state.volume * 100),
            "position": int(state.position) if state.current_song else 0,
            "filter": state.audio_filter,
        }
