"""Resolve media once and start FFmpeg with the first working stream."""

import asyncio
import logging
import re
import shlex
import tempfile
from urllib.parse import parse_qsl, urlencode, urlparse

import discord
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeSearchIE
from yt_dlp.utils import DownloadError

from cogs.media_safety import FFMPEG_INPUT_OPTIONS, SafeYoutubeDL, validate_query, validate_url

log = logging.getLogger("musicbot.audio")
START_TIMEOUT = 4
YOUTUBE_CLIENTS = ("web_embedded", "default")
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


def extract_info(query: str, youtube_clients=YOUTUBE_CLIENTS) -> dict:
    """Blocking: look up a URL or search term, return the first result's info."""
    validate_query(query)
    if urlparse(query).scheme in {"http", "https"}:
        validate_url(query)
    query = single_video_url(query)
    opts = YDL_OPTS
    if not urlparse(query).scheme or YoutubeIE.suitable(query) or YoutubeSearchIE.suitable(query):
        # FFmpeg checks the actual stream. Don't open it twice or use partial HLS audio.
        opts = {
            **YDL_OPTS,
            "check_formats": False,
            "format": "bestaudio[protocol=https]/best[protocol=https]",
            "extractor_args": {"youtube": {
                "player_client": youtube_clients,
                # Different clients can return the same format with independently signed URLs.
                "formats": ["duplicate"],
                "skip": ["hls", "dash"],
            }},
        }
    with SafeYoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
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
        options.extend(["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())])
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
    # The embedded player sometimes returns only a denied muxed stream. Try the
    # default audio clients independently, then refresh the full set once.
    for clients in (None, ("default",), YOUTUBE_CLIENTS):
        if clients:
            try:
                info = await lookup(extract_info, webpage_url, clients)
            except DownloadError:
                log.warning("YouTube stream refresh failed for clients=%s", clients)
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


def first_packet(source: discord.AudioSource) -> bytes:
    packet = source.read()
    while packet.startswith((b"OpusHead", b"OpusTags")):
        packet = source.read()
    return packet


async def open_stream(info: dict, lookup, *, offset: float = 0) -> tuple[discord.AudioSource, bytes]:
    async for fmt in stream_candidates(info, lookup):
        await asyncio.to_thread(validate_url, fmt["url"])
        options = stream_input_options(fmt)
        if offset:
            options.extend(["-ss", str(offset)])
        # FFmpeg includes signed URLs in errors. Only log a status code or a fixed reason.
        with tempfile.TemporaryFile() as stderr:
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
                reason = f"HTTP {status[1].decode()}"
            log.warning("No audio from format %s: %s", fmt.get("format_id"), reason)
    raise ValueError("No playable stream was available.")
