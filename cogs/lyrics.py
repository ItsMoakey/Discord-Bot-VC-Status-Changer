"""Look up and match lyrics for the Rust player."""
from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

import aiohttp

log = logging.getLogger("musicbot.lyrics")
LRCLIB_URL = "https://lrclib.net/api/search"
STAMP = re.compile(r"\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]")
DECORATION = re.compile(
    r"\s*[\[(][^\])]*(?:official|lyrics?|audio|video|visuali[sz]er|hd|4k)[^\])]*[\])]",
    re.IGNORECASE,
)


def clean_title(value: str) -> str:
    value = DECORATION.sub("", value)
    return re.sub(r"\s+", " ", value).strip(" -–—|")


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def similarity(left: str, right: str) -> float:
    left, right = normalized(left), normalized(right)
    if not left or not right:
        return 0.0
    return max(
        SequenceMatcher(None, left, right).ratio(),
        SequenceMatcher(None, " ".join(sorted(left.split())), " ".join(sorted(right.split()))).ratio(),
    )


def parse_lrc(value: str) -> list[tuple[float, str]]:
    """Parse global millisecond offset, multiple timestamps and decimal fractions."""
    offsets = re.findall(r"\[offset:\s*([+-]?\d+)\s*\]", value, re.IGNORECASE)
    offset = int(offsets[-1]) / 1000 if offsets else 0.0
    lines: list[tuple[float, str]] = []
    for raw in value.splitlines():
        stamps = list(STAMP.finditer(raw))
        if not stamps:
            continue
        text = STAMP.sub("", raw).strip()
        text = re.sub(r"<\d+:\d{1,2}(?:[.:]\d{1,3})?>", "", text).strip()
        if not text:
            continue
        for stamp in stamps:
            minutes, seconds, fraction = stamp.groups()
            if int(seconds) >= 60:
                continue
            time = int(minutes) * 60 + int(seconds)
            if fraction:
                time += int(fraction) / 10 ** len(fraction)
            lines.append((max(0.0, time + offset), text))
    return sorted(set(lines), key=lambda line: line[0])


@dataclass
class Lyrics:
    synced: list[tuple[float, str]] = field(default_factory=list)
    plain: str = ""
    status: str = "No confidently matching lyrics were found on LRCLIB. Playback is still available."


async def lookup_lyrics(info: dict) -> Lyrics:
    """Reject loose search hits rather than singing an unrelated song."""
    video_title = clean_title(str(info.get("title") or ""))
    artist = str(info.get("artist") or "").strip()
    track = str(info.get("track") or "").strip()
    if not track and re.search(r"\s[-–—]\s", video_title):
        inferred_artist, inferred_track = re.split(r"\s[-–—]\s", video_title, maxsplit=1)
        artist, track = artist or inferred_artist, inferred_track
    # An uploader/channel is not necessarily the recording artist.
    expected = clean_title(track) if track else video_title
    duration = info.get("duration")
    queries: list[dict[str, str]] = []
    if artist and expected:
        queries.append({"artist_name": artist, "track_name": expected})
    if video_title:
        queries.append({"q": video_title})
    candidates: list[tuple[float, dict, bool]] = []
    failed = False
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "DiscordVCKaraoke/1.0"}) as client:
            for query in queries:
                try:
                    async with client.get(LRCLIB_URL, params=query) as response:
                        response.raise_for_status()
                        results = await response.json()
                    if not isinstance(results, list):
                        failed = True
                        continue
                    for item in results:
                        if not isinstance(item, dict):
                            continue
                        result_track = str(item.get("trackName") or "")
                        title_score = similarity(expected, result_track)
                        artist_score = similarity(artist, str(item.get("artistName") or "")) if artist else 0.0
                        if title_score < 0.83 or (artist and artist_score < 0.72):
                            continue
                        # A different-length music video can still use the same plain lyrics,
                        # but must never inherit that recording's timestamps.
                        result_duration = item.get("duration")
                        timing_matches = False
                        duration_score = 0.0
                        if (
                            isinstance(duration, (float, int)) and duration > 0
                            and isinstance(result_duration, (float, int))
                        ):
                            difference = abs(duration - result_duration)
                            tolerance = max(10.0, min(25.0, duration * 0.07))
                            timing_matches = difference <= tolerance
                            duration_score = max(0.0, 1 - difference / tolerance)
                        if not timing_matches and (title_score < 0.95 or artist_score < 0.9):
                            continue
                        if not artist and title_score < 0.95:
                            continue
                        if item.get("plainLyrics") or item.get("syncedLyrics"):
                            score = title_score * 0.6 + artist_score * 0.25 + duration_score * 0.15
                            candidates.append((score, item, timing_matches))
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    failed = True
                    log.info("LRCLIB lookup failed", exc_info=True)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        failed = True
        log.info("LRCLIB connection failed", exc_info=True)
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    if candidates:
        # Prefer usable synchronization among comparably close matches, not a worse recording.
        best_score = candidates[0][0]
        comparable = [item for score, item, timing_matches in candidates
                      if timing_matches and score >= best_score - 0.06]
        for item in comparable:
            synced = parse_lrc(str(item.get("syncedLyrics") or ""))
            within_audio = not isinstance(duration, (int, float)) or not synced or synced[-1][0] <= duration + 10
            if len(synced) >= 2 and synced[-1][0] > synced[0][0] and within_audio:
                plain = str(item.get("plainLyrics") or "") or "\n".join(text for _, text in synced)
                return Lyrics(synced, plain, "Synchronized lyrics from LRCLIB")
        for _, item, _ in candidates:
            plain = str(item.get("plainLyrics") or "").strip()
            if not plain:
                # Unusable timing need not discard the lyric text itself.
                plain = "\n".join(
                    STAMP.sub("", line).strip()
                    for line in str(item.get("syncedLyrics") or "").splitlines()
                    if STAMP.search(line)
                ).strip()
                plain = re.sub(r"<\d+:\d{1,2}(?:[.:]\d{1,3})?>", "", plain)
            if plain:
                return Lyrics([], plain, "Plain lyrics from LRCLIB; synchronized lyrics are unavailable.")
    if failed:
        return Lyrics(status="Lyrics lookup was unavailable or no safe match was found. Playback will continue without lyrics.")
    return Lyrics()
