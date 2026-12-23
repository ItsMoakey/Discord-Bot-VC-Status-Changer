"""Per-server playback state, voice connections and queue advancement."""

import asyncio
import logging
import os
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import discord
from discord.ext import commands

from cogs.audio import extract_info, open_stream
from cogs.lyrics import LyricsSession
from cogs.messages import PublicMessageError
from cogs.music_controls import PlaybackPanels

if TYPE_CHECKING:
    from cogs.karaoke import KaraokeSession

log = logging.getLogger("musicbot.player")
IDLE_LEAVE_SECONDS = 10
STARTUP_SECONDS = max(1, int(os.getenv("PLAYBACK_START_TIMEOUT") or 20))


class Skipped(Exception):
    """The loading task was stopped, not the caller waiting on it."""


@dataclass
class Track:
    title: str
    webpage_url: str
    duration: int | None
    requester: str
    karaoke: "KaraokeSession | None" = None
    lyrics: LyricsSession | None = None
    requested_at: float | None = None
    skipped: bool = False
    retried: bool = False


class GuildState:
    def __init__(self):
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.loop = False
        self.text_channel: discord.abc.Messageable | None = None
        self.idle_task: asyncio.Task | None = None
        self.pending_requests = 0
        self.panel: discord.WebhookMessage | None = None
        self.notice = ""
        self.request_lock = asyncio.Lock()
        self.loading: asyncio.Future | None = None
        self.joining = None
        self.karaoke_request: tuple[discord.abc.Connectable, asyncio.Task] | None = None

    async def load(self, work, started):
        self.loading = asyncio.ensure_future(work)
        try:
            async with asyncio.timeout_at(started + STARTUP_SECONDS):
                return await self.loading
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise Skipped from None
        finally:
            self.loading = None


class Player:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.states: dict[int, GuildState] = {}
        self.media_jobs = asyncio.Semaphore(4)
        self.join_sound_file = Path(os.getenv("JOIN_SOUND_FILE") or "join.mp3")
        self.voice_locks = WeakValueDictionary()
        self.play_locks = WeakValueDictionary()
        self.cooldowns = {}
        self.panels = PlaybackPanels(bot)

    def state(self, guild: discord.Guild) -> GuildState:
        state = self.states.get(guild.id)
        if state is None:
            state = self.states[guild.id] = GuildState()
        return state

    async def lookup_media(self, function, *args):
        await self.media_jobs.acquire()
        try:
            worker = asyncio.get_running_loop().run_in_executor(None, function, *args)
        except BaseException:
            self.media_jobs.release()
            raise

        def release(result):
            self.media_jobs.release()
            if not result.cancelled():
                result.exception()

        # Cancelling a request doesn't stop its thread. Keep the slot until the lookup exits.
        worker.add_done_callback(release)
        return await asyncio.shield(worker)

    @asynccontextmanager
    async def preparing_track(self, guild: discord.Guild):
        """Pending lookup/separation is work, not an idle voice connection."""
        state = self.state(guild)
        state.pending_requests += 1
        if state.idle_task:
            state.idle_task.cancel()
            state.idle_task = None
        try:
            yield
        finally:
            state.pending_requests -= 1
            vc = guild.voice_client
            if (
                self.states.get(guild.id) is state
                and not state.pending_requests
                and vc is not None
                and not vc.is_playing()
                and not vc.is_paused()
                and not state.queue
            ):
                if state.idle_task:
                    state.idle_task.cancel()
                state.idle_task = asyncio.create_task(self.leave_after_idle(guild))

    # ---------- playback core ----------

    async def leave_after_idle(self, guild: discord.Guild):
        """Disconnect once the music has ended, unless something new starts in the meantime."""
        await asyncio.sleep(IDLE_LEAVE_SECONDS)
        vc = guild.voice_client
        state = self.states.get(guild.id)
        if vc is None or vc.is_playing() or vc.is_paused() or (state and (state.current or state.queue or state.pending_requests)):
            return
        if state:
            state.idle_task = None
        await self.disconnect(guild)

    async def open_track(self, track, info, frames):
        if track.karaoke:
            return discord.FFmpegOpusAudio(
                track.karaoke.audio_path, codec="copy", options="-vn -page_duration 100000",
            ), b""
        info = info or await self.lookup_media(extract_info, track.webpage_url)
        track.title = info.get("title") or track.title
        track.webpage_url = info.get("webpage_url") or track.webpage_url
        track.duration = info.get("duration") or track.duration
        return await open_stream(info, self.lookup_media, offset=frames / 50)

    async def play_next(
        self, guild: discord.Guild, first: discord.WebhookMessage | None = None,
        header: str = "", completed: Track | None = None,
        ready_stream: tuple[Track, dict] | None = None,
        ended: bool = False, failed: bool = False,
    ):
        async with self.play_locks.setdefault(guild.id, asyncio.Lock()):
            state = self.states.get(guild.id)
            if state is None or (completed is not None and state.current is not completed):
                return
            vc = guild.voice_client
            if completed is None and vc and (vc.is_playing() or vc.is_paused()):
                return
            if state.idle_task:
                state.idle_task.cancel()
                state.idle_task = None
            resume = False
            if ended and completed and not completed.skipped:
                elapsed = completed.lyrics.frames / 50
                if failed or (completed.duration and elapsed + 2 < completed.duration):
                    resume = not completed.karaoke and not completed.retried
                    log.warning("Playback interrupted guild=%s elapsed=%.2fs retry=%s", guild.id, elapsed, resume)
                    if not resume:
                        state.loop = False
                        header = "Playback was interrupted. Skipping.\n"
            while True:
                previous = state.current
                track = previous if (resume or state.loop) and previous else (
                    state.queue.popleft() if state.queue else None
                )
                state.current = track
                prepared_stream = (
                    ready_stream[1] if ready_stream is not None and ready_stream[0] is track else None
                )
                ready_stream = None
                if previous is not track and previous and previous.lyrics:
                    await previous.lyrics.finish()
                    if self.states.get(guild.id) is not state or state.current is not track:
                        return
                vc = guild.voice_client
                if vc is None:
                    await self.clear_tracks(state, "Disconnected")
                    await self.panels.refresh_panel(guild, state)
                    return
                if track is None:
                    await self.panels.announce(state, header.rstrip(), first)
                    state.idle_task = asyncio.create_task(self.leave_after_idle(guild))
                    return
                feature = "karaoke" if track.karaoke else "music"
                if track.skipped or not self.bot.features.enabled(guild.id, feature):
                    state.loop = resume = False
                    continue
                source = None
                started = track.requested_at or asyncio.get_running_loop().time()
                track.requested_at = None
                frames = track.lyrics.frames if resume else 0
                track.retried = resume
                resume = False
                try:
                    source, first_packet = await state.load(self.open_track(track, prepared_stream, frames), started)
                    # Discard stale starts if the bot left or the feature changed while opening.
                    if self.states.get(guild.id) is not state or state.current is not track:
                        source.cleanup()
                        return
                    if track.skipped or not self.bot.features.enabled(guild.id, feature):
                        source.cleanup()
                        state.loop = False
                        continue
                    if track.lyrics is None:
                        track.lyrics = LyricsSession(
                            self.bot, state.text_channel, track.title,
                            info={"title": track.title, "duration": track.duration},
                        )
                    source = track.lyrics.wrap_source(source, first_packet, offset_frames=frames)

                    def after(err, played=track):
                        asyncio.run_coroutine_threadsafe(
                            self.play_next(guild, completed=played, ended=True, failed=err is not None),
                            self.bot.loop,
                        )

                    vc.play(source, after=after)
                except Skipped:
                    if self.states.get(guild.id) is not state or state.current is not track:
                        return
                    state.loop = False
                    continue
                except Exception as error:
                    if source is not None:
                        source.cleanup()
                    if self.states.get(guild.id) is not state or state.current is not track:
                        return
                    log.warning("Startup failed guild=%s elapsed=%.2fs error=%s",
                                guild.id, asyncio.get_running_loop().time() - started, type(error).__name__)
                    state.loop = False
                    header += f"Couldn't play **{track.title}**, skipping.\n"
                    continue
                log.info("Playback started guild=%s karaoke=%s elapsed=%.2fs offset=%.2fs",
                         guild.id, bool(track.karaoke), asyncio.get_running_loop().time() - started, frames / 50)
                track.lyrics.start()
                await self.panels.announce(state, header.rstrip(), first, fresh=track is not previous)
                return

    async def clear_tracks(self, state: GuildState, reason: str):
        if state.loading:
            state.loading.cancel()
        if state.karaoke_request and state.karaoke_request[1] is not asyncio.current_task():
            state.karaoke_request[1].cancel()
        tracks = list(state.queue)
        if state.current:
            tracks.append(state.current)
        state.queue.clear()
        state.current = None
        state.loop = False
        if state.idle_task:
            state.idle_task.cancel()
            state.idle_task = None
        for track in tracks:
            if track.lyrics:
                await track.lyrics.finish(reason)

    async def disconnect(self, guild: discord.Guild, reason: str = "Disconnected"):
        state = self.states.pop(guild.id, None)
        vc = guild.voice_client
        if vc:
            vc.stop()
            if vc.source:
                vc.source.cleanup()
            await vc.disconnect()
        if state:
            await self.clear_tracks(state, reason)
            state.notice = reason
            await self.panels.refresh_panel(guild, state)

    async def on_feature_toggle(self, guild: discord.Guild, feature: str, enabled: bool):
        if enabled or feature not in {"music", "karaoke"}:
            return
        state = self.states.get(guild.id)
        if state is None:
            return

        def matches(track):
            return bool(track.karaoke) == (feature == "karaoke")

        removed = [track for track in state.queue if matches(track)]
        state.queue = deque(track for track in state.queue if not matches(track))
        for track in removed:
            if track.lyrics:
                await track.lyrics.finish("Karaoke disabled" if feature == "karaoke" else "Music disabled")
        current = state.current
        if current and matches(current):
            state.loop = False
            current.skipped = True
            if state.loading:
                state.loading.cancel()
            vc = guild.voice_client
            if vc and (vc.is_playing() or vc.is_paused()):
                vc.stop()
            await self.play_next(guild, completed=current)
        await self.panels.refresh_panel(guild, state)

    async def play_join_sound(self, vc: discord.VoiceClient):
        """Finish the local arrival clip before /play starts using the audio player."""
        if not self.bot.features.enabled(vc.guild.id, "join_sound"):
            return
        if not self.join_sound_file.is_file():
            log.warning("Join sound file not found: %s; continuing without it", self.join_sound_file)
            return

        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def complete(error):
            if not finished.done():
                finished.set_result(error)

        def after(error):
            loop.call_soon_threadsafe(complete, error)

        source = None
        try:
            source = discord.FFmpegPCMAudio(str(self.join_sound_file), options="-vn")
            vc.play(source, after=after)
        except (OSError, discord.ClientException) as e:
            if source is not None:
                source.cleanup()
            log.warning("Couldn't start join sound %s: %s", self.join_sound_file, e)
            return
        try:
            error = await finished
            if error:
                log.warning("Join sound playback failed: %s", error)
        except asyncio.CancelledError:
            if vc.source is source:
                vc.stop()
            raise

    async def join_voice(self, guild: discord.Guild, channel: discord.abc.Connectable) -> discord.VoiceClient:
        # Other /play requests must wait for both the connection and its arrival clip.
        async with self.voice_locks.setdefault(guild.id, asyncio.Lock()):
            vc = guild.voice_client
            if vc is None:
                try:
                    vc = await channel.connect(timeout=STARTUP_SECONDS)
                except asyncio.CancelledError:
                    if guild.voice_client:
                        await guild.voice_client.disconnect(force=True)
                    raise
                state = self.state(guild)
                if state.idle_task:
                    state.idle_task.cancel()
                    state.idle_task = None
                await self.play_join_sound(vc)
            elif vc.channel != channel:
                raise PublicMessageError("You must be in my voice channel to change playback.")
            return vc
