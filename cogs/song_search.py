"""Look up song metadata for Discord autocomplete, without resolving audio streams."""

import asyncio
import logging
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import monotonic

import discord
import requests
from discord import app_commands
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError

from cogs.media_safety import validate_query
from cogs.music_controls import fmt_duration

log = logging.getLogger("musicbot.search")
RESULT_LIMIT = 10
SEARCH_TIMEOUT = 2.0
CACHE_SECONDS = 30
CACHE_LIMIT = 48
_worker = threading.local()


def _search(query: str) -> list[dict]:
    # Reuse connections without sharing a mutable client between worker threads.
    if not hasattr(_worker, "client"):
        session = requests.Session()
        session.request = partial(session.request, timeout=SEARCH_TIMEOUT)
        _worker.client = YTMusic(requests_session=session)
    return _worker.client.search(query, filter="songs", limit=RESULT_LIMIT)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class SongSearch:
    def __init__(self):
        # Slow suggestions must not take playback's lookup slots or executor threads.
        self.workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="song-search")
        self.latest: dict[int, int] = {}
        self.cache: OrderedDict[str, tuple[float, list[app_commands.Choice[str]]]] = OrderedDict()
        self.recent: OrderedDict[str, tuple[str, int]] = OrderedDict()

    def close(self):
        self.workers.shutdown(wait=False, cancel_futures=True)

    async def choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        user_id = interaction.user.id
        self.latest[user_id] = interaction.id
        try:
            query = current.strip()
            if (len(query) < 2 or "://" in query or query.lower().startswith("www.")
                    or re.match(r"\S+\.\w+/", query)):
                return []
            try:
                validate_query(query)
            except ValueError:
                return []

            key = query.casefold()
            if cached := self.cache.get(key):
                expires, choices = cached
                if expires > monotonic() and all(choice.value in self.recent for choice in choices):
                    self.cache.move_to_end(key)
                    for choice in choices:
                        self.recent.move_to_end(choice.value)
                    return choices
                del self.cache[key]

            # Wait for a pause in typing. Discord needs a reply within three seconds.
            await asyncio.sleep(0.2)
            if self.latest.get(user_id) != interaction.id:
                return []
            try:
                async with asyncio.timeout(SEARCH_TIMEOUT):
                    rows = await asyncio.get_running_loop().run_in_executor(self.workers, _search, query)
            except (TimeoutError, requests.RequestException, YTMusicError, ValueError, KeyError, IndexError) as error:
                log.debug("Song suggestions unavailable: %s", type(error).__name__)
                return []
            if self.latest.get(user_id) != interaction.id:
                return []
            choices = self._choices(rows)
            if choices:
                self.cache[key] = (monotonic() + CACHE_SECONDS, choices)
                self.cache.move_to_end(key)
                if len(self.cache) > CACHE_LIMIT:
                    self.cache.popitem(last=False)
            return choices
        finally:
            if self.latest.get(user_id) == interaction.id:
                del self.latest[user_id]

    def _choices(self, rows: list[dict]) -> list[app_commands.Choice[str]]:
        choices = []
        seen = set()
        for row in rows:
            video_id = row.get("videoId") or ""
            title = (row.get("title") or "").strip()
            artists = ", ".join(a["name"] for a in row.get("artists") or [] if a.get("name"))
            seconds = row.get("duration_seconds")
            if (not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or video_id in seen
                    or not row.get("isAvailable", True) or not title or not artists or not seconds):
                continue
            seen.add(video_id)
            url = f"https://www.youtube.com/watch?v={video_id}"
            duration = f" [{fmt_duration(seconds).zfill(5)}]"
            # Keep the artist and time visible within Discord's 100-character limit.
            room = 100 - len(duration) - len(" - ")
            artist = _shorten(artists, max(room // 2, room - len(title)))
            name = f"{_shorten(title, room - len(artist))} - {artist}{duration}"
            choices.append(app_commands.Choice(name=name, value=url))
            # A queued selection can show its name before yt-dlp runs. The URL works
            # independently of this cache, even if the bot restarts before submission.
            self.recent[url] = (f"{title} - {artists}", seconds)
            self.recent.move_to_end(url)
            if len(self.recent) > 512:
                self.recent.popitem(last=False)
            if len(choices) == RESULT_LIMIT:
                break
        return choices


async def suggest_songs(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    music = interaction.client.get_cog("Music")
    if music is None or interaction.guild_id is None:
        return []
    return await music.songs.choices(interaction, current)
