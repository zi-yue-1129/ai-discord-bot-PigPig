"""Playback sources beyond YouTube: link classification, Spotify lookup and SoundCloud helpers."""

from __future__ import annotations

import asyncio
import html
import http.client
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from addons.logging import get_logger

log = get_logger(server_id="Bot", source=__name__)

# Exact hosts only: other subdomains (consent.youtube.com) forward to any address in the link.
_YOUTU_BE_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}) | _YOUTU_BE_HOSTS
# YouTube pages that forward to an address given in the link.
_YOUTUBE_REDIRECT_PAGES = frozenset({"redirect", "attribution_link", "signin", "logout"})
_SOUNDCLOUD_HOSTS = frozenset({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"})
# Tracks of a set may be listed by their API address.
_SOUNDCLOUD_API_HOSTS = frozenset({"api.soundcloud.com", "api-v2.soundcloud.com"})
_SOUNDCLOUD_SHORT_HOST = "on.soundcloud.com"
_SOUNDCLOUD_SHORT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_SHORT_LINK_TIMEOUT_SECONDS = 10
# Second path segments of a SoundCloud profile that are pages, not a track.
_SOUNDCLOUD_PROFILE_PAGES = frozenset(
    {"likes", "tracks", "albums", "reposts", "popular-tracks", "following", "followers", "comments", "spotlight"}
)
_SPOTIFY_HOST = "open.spotify.com"
_SPOTIFY_ID = re.compile(r"^[A-Za-z0-9]{22}$")
_SPOTIFY_UNSUPPORTED = frozenset({"album", "playlist", "artist", "show", "episode"})
_SPOTIFY_PAGE_LIMIT_BYTES = 2_000_000
_META = r'<meta property="{prop}" content="([^"]*)"'


def _host_matches(host: str, name: str) -> bool:
    """Whether ``host`` is ``name`` or a real subdomain of it (not a look-alike)."""
    return host == name or host.endswith(f".{name}")


def _spotify_track_id(path: str) -> Tuple[Optional[str], Optional[str]]:
    """Returns ``(kind, id)`` of a Spotify path such as ``/intl-ja/track/<id>``."""
    segments = [segment for segment in path.split("/") if segment]
    if segments and segments[0].startswith("intl-"):
        segments = segments[1:]
    if len(segments) < 2:
        return None, None
    return segments[0], segments[1]


def classify_url(query: str, *, allowed_hosts: Tuple[str, ...], spotify_enabled: bool) -> str:
    """Classifies a play request.

    Only hosts in ``allowed_hosts`` (and Spotify track links) are ever treated as links;
    any other URL is just text for a keyword search, so the bot never opens arbitrary
    addresses.

    Args:
        query: What the user typed after ``/play`` (or asked the AI to play).
        allowed_hosts: Sites yt-dlp may open (their known subdomains included).
        spotify_enabled: Whether Spotify track links are recognized.

    Returns:
        ``"playlist"``, ``"video"``, ``"spotify"`` (a track to look up), ``"spotify_unsupported"``
        (an album, playlist or other Spotify page) or ``"search"``.
    """
    text = query.strip()
    if not text or any(character.isspace() for character in text):
        return "search"
    try:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return "search"
    default_ports = {"http": 80, "https": 443}
    if (parsed.scheme not in default_ports or parsed.username is not None
            or parsed.password is not None or port not in (None, default_ports[parsed.scheme])):
        return "search"

    if host == _SPOTIFY_HOST:
        if not spotify_enabled:
            return "search"
        kind, item_id = _spotify_track_id(parsed.path)
        if kind == "track" and item_id and _SPOTIFY_ID.match(item_id):
            return "spotify"
        return "spotify_unsupported" if kind in _SPOTIFY_UNSUPPORTED else "search"

    if not any(_host_matches(host, allowed) for allowed in allowed_hosts):
        return "search"
    segments = [segment for segment in unquote(parsed.path).split("/") if segment]
    if host in _YOUTUBE_HOSTS:
        if segments and segments[0].lower() in _YOUTUBE_REDIRECT_PAGES:
            return "search"
        return "playlist" if "list" in parse_qs(parsed.query) else "video"
    if host == _SOUNDCLOUD_SHORT_HOST:
        return "video" if len(segments) == 1 else "search"
    if host in _SOUNDCLOUD_API_HOSTS:
        return "video" if len(segments) == 2 and segments[0] == "tracks" else "search"
    if host in _SOUNDCLOUD_HOSTS:
        if len(segments) >= 3 and segments[1] == "sets":
            return "playlist"
        if len(segments) == 2 and segments[1] not in _SOUNDCLOUD_PROFILE_PAGES and segments[1] != "sets":
            return "video"
    return "search"


def extract_youtube_id(url: str) -> Optional[str]:
    """Reads the video ID from a YouTube link.

    Args:
        url: A link in any YouTube form.

    Returns:
        The video ID, or None when ``url`` is not a YouTube video link.
    """
    text = url.strip()
    if not text or " " in text:
        return None
    parsed = urlparse(text if "://" in text else f"https://{text}")
    host = (parsed.hostname or "").lower()
    segments = [segment for segment in parsed.path.split("/") if segment]
    if host in _YOUTU_BE_HOSTS:
        return segments[0] if segments else None
    if host not in _YOUTUBE_HOSTS:
        return None
    if segments and segments[0] in ("shorts", "live", "embed") and len(segments) > 1:
        return segments[1]
    video_ids = parse_qs(parsed.query).get("v")
    return video_ids[0] if video_ids else None


def _http_get(url: str, timeout: float) -> str:
    """Fetches a page as text (at most 2 MB)."""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(_SPOTIFY_PAGE_LIMIT_BYTES).decode("utf-8", "replace")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reports a redirect as an error instead of following it."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """Declines the requested HTTP redirect."""
        return None


def _redirect_target(url: str, timeout: float) -> Optional[str]:
    """Returns where ``url`` redirects to, without opening that address."""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout):
            return None
    except urllib.error.HTTPError as error:
        with error:
            location = error.headers.get("Location")
        return urljoin(url, location) if location else None


async def expand_short_link(url: str) -> str:
    """Turns an ``on.soundcloud.com`` share link into the track link it stands for.

    yt-dlp only opens such links with its generic extractor, which opens any address and is
    therefore switched off.

    Args:
        url: Any link.

    Returns:
        The SoundCloud track link; ``url`` itself when it is not a share link or does not
        lead to a track.
    """
    text = url.strip()
    parsed = urlparse(text if "://" in text else f"https://{text}")
    segments = [segment for segment in parsed.path.split("/") if segment]
    if (parsed.hostname or "").lower() != _SOUNDCLOUD_SHORT_HOST:
        return url
    if len(segments) != 1 or not _SOUNDCLOUD_SHORT_ID.match(segments[0]):
        return url
    try:
        target = await asyncio.to_thread(
            _redirect_target, f"https://{_SOUNDCLOUD_SHORT_HOST}/{segments[0]}", _SHORT_LINK_TIMEOUT_SECONDS
        )
    except (OSError, ValueError, http.client.HTTPException) as error:
        log.warning(f"[音樂] 讀取 SoundCloud 短網址失敗: {error}")
        return url
    if (target and classify_url(target, allowed_hosts=tuple(_SOUNDCLOUD_HOSTS), spotify_enabled=False) == "video"
            and (urlparse(target).hostname or "").lower() in _SOUNDCLOUD_HOSTS):
        return target
    return url


def parse_spotify_page(page: str) -> Optional[str]:
    """Builds a "artist title" search text from a Spotify track page.

    Args:
        page: The HTML of ``open.spotify.com/track/<id>``.

    Returns:
        The search text, or None when the page has no song information.
    """
    title = re.search(_META.format(prop="og:title"), page)
    description = re.search(_META.format(prop="og:description"), page)
    if not title or not description:
        return None
    song = html.unescape(title.group(1)).strip()
    artist = html.unescape(description.group(1)).split("·")[0].strip()
    if not song or not artist:
        return None
    return f"{artist} {song}"


async def fetch_spotify_search_query(url: str, timeout: float) -> Optional[str]:
    """Looks a Spotify track link up and returns "artist title" to search for.

    Only the canonical ``https://open.spotify.com/track/<id>`` page is requested, built
    from the validated track ID, so the link's own query string or path cannot redirect it.

    Args:
        url: A Spotify track link.
        timeout: Seconds to wait for the page.

    Returns:
        The search text, or None when the link is not a track or the page cannot be read.
    """
    kind, track_id = _spotify_track_id(urlparse(url if "://" in url else f"https://{url}").path)
    if kind != "track" or not track_id or not _SPOTIFY_ID.match(track_id):
        return None
    canonical = f"https://{_SPOTIFY_HOST}/track/{track_id}"
    try:
        page = await asyncio.to_thread(_http_get, canonical, timeout)
    except OSError as error:
        log.warning(f"[音樂] 讀取 Spotify 頁面失敗: {error}")
        return None
    return parse_spotify_page(page)


def is_preview_only(info: Dict[str, Any]) -> bool:
    """Whether every audio format of a track is a preview clip (e.g. SoundCloud Go+ tracks).

    Args:
        info: The yt-dlp info dict.

    Returns:
        True when there are formats and all of them are previews.
    """
    formats = info.get("formats") or []
    return bool(formats) and all("preview" in str(item.get("format_id", "")) for item in formats)


def thumbnail_of(info: Dict[str, Any]) -> Optional[str]:
    """Returns the artwork URL of a non-YouTube track.

    YouTube thumbnails are derived from the video ID instead (the listed one may 404).

    Args:
        info: The yt-dlp info dict.

    Returns:
        The artwork URL, or None for YouTube or when there is none.
    """
    if str(info.get("extractor_key", "")).lower().startswith("youtube"):
        return None
    return info.get("thumbnail") or None
