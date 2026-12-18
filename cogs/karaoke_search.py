"""Find streamable YouTube accompaniments without downloading audio."""

import math
import re
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE

from cogs.lyrics import clean_title, normalized
from cogs.music import YDL_OPTS, extract_info, single_video_url

MARKER = re.compile(
    r"\b(?:karaoke|instrumental|backing track|(?:(?:with )?no|without) vocals)\b"
    r"(?:\s+(?:version|with lyrics|in the style of)\b)*", re.IGNORECASE,
)
VOCALS = re.compile(r"\b(?:with (?!no\b)(?:\w+ ){0,2}vocals?|(?:lead|guide) vocals?)\b", re.IGNORECASE)
SONG_FIELDS = ("title", "track", "artist", "duration", "webpage_url")
LOOKUP_OPTS = {**YDL_OPTS, "socket_timeout": 8, "extractor_retries": 0}


class PreparationError(Exception):
    """An error with a safe, actionable explanation for the command's user."""


def song_title(title: str) -> str:
    title = MARKER.sub("", clean_title(title))
    return re.sub(r"\s*[\[(]\s*[\])]", "", title).strip(" -–—|")


def song_words(title: str) -> list[str]:
    return sorted(normalized(song_title(title)).split())


def is_accompaniment(title: str) -> bool:
    return bool(MARKER.search(title) and not VOCALS.search(title))


def is_live(info: dict) -> bool:
    return bool(info.get("is_live") or info.get("is_upcoming") or info.get("live_status") in {"is_live", "is_upcoming"})


def duration_matches(original: dict, candidate: dict) -> bool:
    length = candidate.get("duration")
    if not isinstance(length, (int, float)) or not math.isfinite(length) or length <= 0:
        return False
    expected = original.get("duration")
    return not expected or abs(length - expected) <= max(12, expected * 0.08)


def flat_search(query: str, limit: int) -> list[dict]:
    opts = {**LOOKUP_OPTS, "extract_flat": "in_playlist", "playlistend": limit}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(f"ytsearch{limit}:{query}", download=False).get("entries") or []


def source_info(query: str) -> dict | None:
    if urlparse(query).netloc or YoutubeIE.suitable(query):
        opts = {**LOOKUP_OPTS, "ignore_no_formats_error": True, "playlistend": 1}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(single_video_url(query), download=False)
        if "entries" in info:
            raise PreparationError("Use a single song, not a playlist.")
        return info
    return next((entry for entry in flat_search(query, 1) if entry), None)


def discover_karaoke(query: str) -> tuple[dict | None, dict | None]:
    """Return the original song identity and, if verified, a playable YouTube alternate."""
    try:
        original = source_info(query)
    except yt_dlp.utils.DownloadError:
        return None, None
    if not original:
        return None, None
    if is_live(original):
        raise PreparationError("Live streams and upcoming media cannot be prepared as karaoke.")

    title = str(original.get("title") or "")
    track, artist = original.get("track"), original.get("artist")
    search_title = f"{artist} {track}" if artist and track else song_title(title)
    expected = song_words(search_title)
    metadata = {key: original.get(key) for key in SONG_FIELDS}
    metadata["webpage_url"] = original.get("webpage_url") or original.get("url")
    metadata["title"] = song_title(title) or title
    if not expected:
        return metadata, None

    def playable(candidate: dict) -> dict | None:
        link = candidate.get("webpage_url") or candidate.get("url")
        if not link or not YoutubeIE.suitable(link):
            return None
        try:
            info = extract_info(link, lookup_opts=LOOKUP_OPTS)
        except (yt_dlp.utils.DownloadError, ValueError):
            return None
        actual_title = info.get("title") or ""
        if (not info.get("url") or not info.get("webpage_url") or is_live(info)
                or not is_accompaniment(actual_title) or song_words(actual_title) != expected
                or not duration_matches(original, info)):
            return None
        return {**metadata, "duration": info["duration"], "webpage_url": info["webpage_url"], "url": info["url"]}

    checked = set()
    if is_accompaniment(title):
        candidate = playable(original)
        if candidate:
            return metadata, candidate
        checked.add(metadata["webpage_url"])
    try:
        candidates = flat_search(f"{search_title} karaoke", 5)
    except yt_dlp.utils.DownloadError:
        return metadata, None
    for entry in candidates:
        if not entry or is_live(entry):
            continue
        link = entry.get("url")
        title = entry.get("title") or ""
        if not link or link in checked or not is_accompaniment(title) or song_words(title) != expected:
            continue
        if entry.get("duration") and not duration_matches(original, entry):
            continue
        checked.add(link)
        candidate = playable(entry)
        if candidate:
            return metadata, candidate
    return metadata, None
