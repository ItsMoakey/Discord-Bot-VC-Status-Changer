"""Resolve media once and start FFmpeg with the first working stream."""

import asyncio
import logging
import os
import re
import shlex
import tempfile
from contextlib import contextmanager
from http.cookiejar import MozillaCookieJar
from time import perf_counter_ns
from urllib.parse import parse_qsl, urlencode, urlparse

import discord
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeSearchIE
from yt_dlp.utils import DownloadError

from cogs.media_safety import FFMPEG_INPUT_OPTIONS, SafeYoutubeDL, validate_query, validate_url

log = logging.getLogger("musicbot.audio")
START_TIMEOUT = 4
YOUTUBE_CLIENTS = ("web_embedded", "default")
YOUTUBE_COOKIE_FILE = os.getenv("YOUTUBE_COOKIE_FILE")
YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "socket_timeout": 8,
    "retries": 1,
    "extractor_retries": 1,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "js_runtimes": {"deno": {}, "node": {}},
}

def single_video_url(query: str) -> str:
    parsed = urlparse(query)
    if "list=" in parsed.query:
        # yt-dlp otherwise treats a watch link with a list as a tab, not a video.
        params = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "list"]
        single_video = parsed._replace(query=urlencode(params)).geturl()
        if YoutubeIE.suitable(single_video):
            return single_video
    return query


def _youtube_options(clients):
    return {
        **YDL_OPTS,
        "check_formats": False,
        "format": "bestaudio[protocol=https]/best[protocol=https]",
        "extractor_args": {"youtube": {
            "player_client": clients,
            # Different clients can return the same format with independently signed URLs.
            "formats": ["duplicate"],
            "skip": ["hls", "dash"],
        }},
    }


def _signed_in_video(video_id: str) -> dict:
    """Retry one public video, never a user-provided URL, playlist or search."""
    if not re.fullmatch(r"[\w-]{11}", video_id, re.ASCII):
        raise ValueError("Invalid YouTube video ID.")
    jar = MozillaCookieJar(YOUTUBE_COOKIE_FILE)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, ValueError):
        log.warning("Cannot read YouTube session file")
        raise DownloadError("YouTube session unavailable.") from None

    # Passing cookiefile to yt-dlp would write the jar back on close. Only copy
    # YouTube cookies into this lookup's in-memory jar, never the shared options.
    with SafeYoutubeDL(_youtube_options(("default",))) as ydl:
        for cookie in jar:
            if cookie.domain.lstrip(".") not in {"youtube.com", "www.youtube.com"}:
                continue
            if cookie.expires == 0:
                cookie.expires = None
            if not cookie.is_expired():
                cookie.secure = True
                ydl.cookiejar.set_cookie(cookie)
        if not ydl.get_info_extractor("Youtube").is_authenticated:
            log.warning("YouTube session is missing sign-in cookies or has expired")
            raise DownloadError("YouTube session unavailable.")
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, ie_key="Youtube")
    if (info.get("id") != video_id or info.get("availability") not in {"public", "unlisted"}
            or info.get("age_limit", 0) >= 18):
        raise DownloadError("YouTube video is not available for shared playback.")
    info["_session_used"] = True
    return info


def extract_info(query: str, youtube_clients=None) -> dict:
    """Blocking: look up a URL or search term, return the first result's info."""
    validate_query(query)
    if urlparse(query).scheme in {"http", "https"}:
        validate_url(query)
    query = single_video_url(query)
    opts = YDL_OPTS
    if not urlparse(query).scheme or YoutubeIE.suitable(query) or YoutubeSearchIE.suitable(query):
        opts = _youtube_options(youtube_clients or YOUTUBE_CLIENTS)
    try:
        with SafeYoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
    except DownloadError as error:
        # A search can fail after yt-dlp has already selected the video.
        cause = error.exc_info[1] if error.exc_info else None
        if (not YOUTUBE_COOKIE_FILE or youtube_clients or opts is YDL_OPTS
                or getattr(cause, "ie", None) != "youtube" or not cause.video_id
                or "sign in to confirm" not in str(error).lower()):
            raise
        return _signed_in_video(cause.video_id)
    if "entries" in info:
        if info.get("extractor_key") != "YoutubeSearch":
            raise ValueError("Choose a single song, not a playlist.")
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise ValueError("No results found.")
        info = entries[0]
    return info


def stream_input_options(info: dict) -> list[str]:
    options = [*FFMPEG_INPUT_OPTIONS, "-rw_timeout", "5000000", "-reconnect", "1",
               "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    headers = info.get("http_headers") or {}
    if headers:
        public_headers = "".join(
            f"{k}: {v}\r\n" for k, v in headers.items()
            if k.lower() not in {"cookie", "authorization", "proxy-authorization"}
        )
        if public_headers:
            options.extend(["-headers", public_headers])
    return options


MAX_PLAYLIST = 50
UNAVAILABLE_TITLES = {"[Private video]", "[Deleted video]"}


def is_playlist_url(query: str) -> bool:
    """True for pure playlist links (YouTube /playlist?list=..., SoundCloud /sets/...).
    A normal video link with &list=... on it is NOT a playlist link and plays just that video."""
    if not query.startswith(("http://", "https://")):
        return False
    u = urlparse(query)
    host = u.netloc.lower()
    if "youtube.com" in host:
        return u.path.startswith("/playlist")
    if "soundcloud.com" in host:
        return "/sets/" in u.path
    return False


def extract_playlist(url: str) -> tuple[str, list[dict]]:
    """Blocking: list a playlist's entries (titles/links only, no stream URLs) up to MAX_PLAYLIST."""
    validate_url(url)
    opts = {**YDL_OPTS, "noplaylist": False, "extract_flat": "in_playlist", "playlistend": MAX_PLAYLIST}
    with SafeYoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries:
        raise ValueError("No songs found in that playlist.")
    return info.get("title") or "Playlist", entries


async def stream_candidates(info: dict, lookup):
    """Keep distinct direct URLs, including alternate clients for the same format."""
    if info.get("extractor_key") != "Youtube":
        yield info
        return
    seen = set()
    webpage_url = info["webpage_url"]
    video_id = info.get("id")
    # Reserve the last refresh for a configured session. Never sign in twice.
    for attempt in range(3):
        if attempt:
            try:
                if attempt == 2 and YOUTUBE_COOKIE_FILE and video_id:
                    info = await lookup(_signed_in_video, video_id)
                else:
                    # Try the audio-only lookup before repeating the full client set.
                    clients = ("visionos",) if attempt == 1 else YOUTUBE_CLIENTS
                    info = await lookup(extract_info, webpage_url, clients)
            except DownloadError as error:
                log.warning("YouTube stream refresh %d failed", attempt)
                if attempt == 1 and "sign in to confirm" in str(error).lower() and not YOUTUBE_COOKIE_FILE:
                    # Don't immediately repeat a challenged request. The player's
                    # startup deadline and /skip still apply during this pause.
                    await asyncio.sleep(2)
                continue
        if info["url"] not in seen:
            seen.add(info["url"])
            yield info
        for fmt in reversed(info.get("formats", ())):
            url = fmt.get("url")
            if (not url or url in seen or fmt.get("protocol") != "https"
                    or fmt.get("acodec") in (None, "none") or fmt.get("has_drm")):
                continue
            seen.add(url)
            yield fmt
        if info.get("_session_used"):
            return


def first_packet(source: discord.AudioSource) -> bytes:
    packet = source.read()
    while packet.startswith((b"OpusHead", b"OpusTags")):
        packet = source.read()
    return packet


class StreamUnavailable(ValueError):
    def __init__(self, status: int | None):
        super().__init__("No playable stream was available.")
        self.status = status


@contextmanager
def startup_timer(timings, stage):
    if timings is None:
        yield
        return
    start = perf_counter_ns()
    try:
        yield
    finally:
        timings[stage] += (perf_counter_ns() - start) // 1_000_000


async def open_stream(info: dict, lookup, *, offset: float = 0, timings=None) -> tuple[discord.AudioSource, bytes]:
    last_status = None
    async for fmt in stream_candidates(info, lookup):
        await asyncio.to_thread(validate_url, fmt["url"])
        options = stream_input_options(fmt)
        if offset:
            options.extend(["-ss", str(offset)])
        # FFmpeg includes signed URLs in errors. Only log a status code or a fixed reason.
        with tempfile.TemporaryFile() as stderr, startup_timer(timings, "ffmpeg_ms"):
            source = discord.FFmpegOpusAudio(
                fmt["url"], before_options=shlex.join(options),
                options="-loglevel error -vn -frame_duration 20 -page_duration 100000", stderr=stderr,
            )
            try:
                packet = await asyncio.wait_for(asyncio.to_thread(first_packet, source), START_TIMEOUT)
                if packet:
                    return source, packet
                reason = "empty stream"
            except (asyncio.TimeoutError, OSError, discord.DiscordException) as error:
                reason = type(error).__name__
            except BaseException:
                source.cleanup()
                raise
            source.cleanup()
            stderr.seek(0)
            status = re.search(rb"(?:HTTP error|Server returned) ([45]\d\d)\b", stderr.read(8192))
            if status:
                last_status = int(status[1])
                reason = f"HTTP {last_status}"
            log.warning("No audio from format %s: %s", fmt.get("format_id"), reason)
    raise StreamUnavailable(last_status)
