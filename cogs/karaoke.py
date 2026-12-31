"""Optional karaoke separation, with cancellable preparation and LRCLIB lyrics."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from yt_dlp.utils import DownloadError
from cogs.lyrics import LyricsSession
from cogs.messages import PublicMessageError
from cogs.audio import extract_info, is_playlist_url, stream_candidates, stream_input_options, validate_query
from cogs.media_safety import validate_url
from cogs.player import Track
from cogs.song_search import suggest_songs

log = logging.getLogger("musicbot.karaoke")
PCM_RATE = 44100
DEFAULT_MAX_SECONDS = 600


def _positive_setting(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name) or default)
        if value < 1:
            raise ValueError
    except ValueError:
        raise ValueError(f"{name} must be a positive integer.") from None
    return value


class PreparationError(Exception):
    """A preparation failure that can be shown in Discord."""


class DecodeError(PreparationError):
    """FFmpeg couldn't read this format. Another format may still work."""


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if os.name == "nt":
        # Kill FFmpeg/data-loader descendants too, before TemporaryDirectory cleanup.
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def run_process(args: list[str], root: Path, stage: str) -> None:
    """Discard untrusted, potentially unbounded diagnostics and reap cancelled process trees."""
    flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        cwd=Path(__file__).resolve().parents[1] if stage == "separation" else root, **flags,
    ))
    try:
        process = await asyncio.shield(spawn)
        code = await process.wait()
    except asyncio.CancelledError:
        # Cancellation between spawn and assignment must not orphan a process.
        while not spawn.done():
            try:
                await asyncio.shield(spawn)
            except asyncio.CancelledError:
                continue
        cleanup = asyncio.create_task(terminate_process(spawn.result()))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise
    except FileNotFoundError:
        raise PreparationError(
            "FFmpeg was not found. Install FFmpeg and put ffmpeg on the bot's PATH, then try again."
            if stage != "separation" else "Could not start the separation worker. Check the bot's Python installation."
        ) from None
    if code:
        log.warning("Karaoke %s failed (exit %s)", stage, code)
        if stage == "decode":
            raise DecodeError("Couldn't read audio from the selected song. No track was queued.")
        if stage == "separation":
            raise PreparationError(
                "Instrumental separation failed. Use the documented environment for KARAOKE_BACKEND "
                "with matching PyTorch and audio dependencies, and ensure FFmpeg is on PATH. "
                "The first run downloads model weights and needs internet access "
                "and free disk/RAM. Check KARAOKE_DEVICE; "
                "cuda requires compatible CUDA/ROCm PyTorch and drivers (Vulkan is unsupported). The original vocals were not played."
            )
        raise PreparationError("FFmpeg could not encode the instrumental. Check that FFmpeg includes libopus.")


class Instrumental:
    """One immutable file, retained by the cache or by queued and playing tracks."""

    def __init__(self, info: dict, temporary: tempfile.TemporaryDirectory, audio_path: Path):
        self.info = info
        self.temporary = temporary
        self.audio_path = str(audio_path)
        self.size = audio_path.stat().st_size
        self.users = 1
        self.cached = False

    def release(self) -> None:
        self.users -= 1
        self.cleanup_if_unused()

    def cleanup_if_unused(self) -> None:
        if not self.cached and self.users == 0:
            self.temporary.cleanup()


class InstrumentalCache:
    def __init__(self, limit: int):
        self.limit = limit
        self.size = 0
        self.entries: OrderedDict[str, Instrumental] = OrderedDict()

    def acquire(self, url: str) -> Instrumental | None:
        item = self.entries.get(url)
        if item is not None:
            self.entries.move_to_end(url)
            item.users += 1
        return item

    def remember(self, item: Instrumental) -> None:
        url = item.info["webpage_url"]
        if item.size > self.limit or url in self.entries:
            return
        while self.size + item.size > self.limit:
            self.evict_oldest()
        self.entries[url] = item
        item.cached = True
        self.size += item.size

    def evict_oldest(self) -> None:
        _, item = self.entries.popitem(last=False)
        self.size -= item.size
        item.cached = False
        item.cleanup_if_unused()

    def clear(self) -> None:
        while self.entries:
            self.evict_oldest()


def _check_duration(info: dict, max_seconds: int) -> None:
    if info.get("is_live") or info.get("is_upcoming") or info.get("live_status") in {"is_live", "is_upcoming"}:
        raise PreparationError("Live and upcoming streams can't be prepared as karaoke.")
    duration = info.get("duration")
    if duration is not None:
        if not math.isfinite(duration) or duration <= 0:
            raise PreparationError("Choose a finite song for karaoke.")
        if duration > max_seconds:
            raise PreparationError(f"Karaoke songs can't be longer than {max_seconds} seconds.")


async def prepare_audio(info: dict, lookup, max_seconds: int | None = None) -> Instrumental:
    if max_seconds is None:
        max_seconds = _positive_setting("KARAOKE_MAX_SECONDS", DEFAULT_MAX_SECONDS)
    max_frames = PCM_RATE * max_seconds
    temporary = tempfile.TemporaryDirectory(prefix="discord-karaoke-")
    audio_path = Path(temporary.name) / "instrumental.opus"
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1"]
    try:
        with tempfile.TemporaryDirectory(dir=temporary.name) as work:
            root = Path(work)
            wav = root / "input.wav"
            async for fmt in stream_candidates(info, lookup):
                _check_duration(fmt, max_seconds)
                await asyncio.to_thread(validate_url, fmt["url"])
                # Count samples after resampling, not timestamps. Keep one extra frame
                # to distinguish an exact fit from an overlong or unbounded source.
                try:
                    await run_process([
                        *ffmpeg, "-xerror", *stream_input_options(fmt), "-i", fmt["url"],
                        "-vn", "-map_metadata", "-1", "-map_chapters", "-1",
                        "-af", f"aresample={PCM_RATE},atrim=end_sample={max_frames + 1}",
                        "-ac", "2", "-c:a", "pcm_s16le", "-fs", str(max_frames * 4 + 65536), str(wav),
                    ], root, "decode")
                    with wave.open(str(wav), "rb") as decoded:
                        frames = decoded.getnframes()
                except (DecodeError, wave.Error, EOFError):
                    continue
                if frames > max_frames:
                    raise PreparationError(f"Karaoke songs can't be longer than {max_seconds} seconds.")
                if frames:
                    break
            else:
                raise PreparationError("Couldn't read audio from the selected song. No track was queued.")
            await run_process([
                sys.executable, str(Path(__file__).with_name("karaoke_worker.py")), str(root / "stems"), str(wav),
            ], root, "separation")
            instrumental = root / "stems" / "no_vocals.wav"
            if not instrumental.is_file() or instrumental.stat().st_size <= 44:
                raise PreparationError("Separation finished without a usable instrumental. No original audio was queued.")
            await run_process([
                *ffmpeg, "-i", str(instrumental), "-vn", "-c:a", "libopus",
                "-ar", "48000", "-ac", "2", "-b:a", "128k", "-frame_duration", "20", str(audio_path),
            ], root, "ffmpeg")
        metadata = {key: info.get(key) for key in ("webpage_url", "title", "artist", "track")}
        metadata["duration"] = max(1, round(frames / PCM_RATE))
        return Instrumental(metadata, temporary, audio_path)
    except BaseException:
        temporary.cleanup()
        raise


class KaraokeSession(LyricsSession):
    """Prepared instrumental resources, with the shared optional lyrics display."""

    def __init__(self, instrumental: Instrumental, interaction, title: str, info: dict):
        super().__init__(interaction.client, interaction.channel, title, info=info, enabled=True)
        self.instrumental = instrumental
        self.enqueued = False

    @property
    def audio_path(self) -> str | None:
        return self.instrumental.audio_path if self.instrumental else None

    def release_audio(self) -> None:
        try:
            super().release_audio()
        finally:
            if self.instrumental:
                # FFmpeg holds the file open on Windows until source cleanup.
                self.instrumental.release()
                self.instrumental = None


class PreparationProgress:
    """One durable webhook message for the entire preparation lifecycle."""

    def __init__(self, interaction: discord.Interaction):
        self.interaction = interaction
        self.message: discord.WebhookMessage | None = None

    async def start(self) -> None:
        self.message = await self.interaction.client.messages.send(
            self.interaction.channel, "Preparing the instrumental. This may take a few minutes.",
        )
        try:
            await self.interaction.delete_original_response()
        except discord.HTTPException:
            pass

    async def finish(self, accepted: bool) -> None:
        if self.message is None:
            return
        text = (
            "Karaoke ready."
            if accepted else "Karaoke not queued."
        )
        try:
            await self.interaction.client.messages.edit(self.message, text)
        except PublicMessageError:
            log.warning("Couldn't finalize karaoke preparation progress")


@dataclass
class _Preparation:
    query: str
    task: asyncio.Task[Instrumental]
    url: str | None = None
    waiters: int = 0


class Karaoke(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.preparations: dict[int, asyncio.Task] = {}
        self.heavy_jobs = asyncio.Semaphore(_positive_setting("KARAOKE_CONCURRENCY", 2))
        self.max_seconds = _positive_setting("KARAOKE_MAX_SECONDS", DEFAULT_MAX_SECONDS)
        self.pending: dict[str, _Preparation] = {}
        self.resolved: dict[str, _Preparation] = {}
        cache_mb = int(os.getenv("KARAOKE_CACHE_MB") or "256")
        if cache_mb < 0:
            raise ValueError("KARAOKE_CACHE_MB must be a non-negative integer.")
        self.cache = InstrumentalCache(cache_mb * 1024 * 1024)

    async def prepare_instrumental(self, query: str, music, progress: PreparationProgress | None = None) -> Instrumental:
        cached = self.cache.acquire(query)
        if cached is not None:
            return cached
        if progress is not None:
            await progress.start()
        job = self.resolved.get(query) or self.pending.get(query)
        if job is None:
            job = self.pending[query] = _Preparation(query, asyncio.create_task(self._prepare(query, music)))
        return await self._acquire(job)

    async def _acquire(self, job: _Preparation) -> Instrumental:
        # The task owns one lease until every waiter has taken its own or cancelled.
        job.waiters += 1
        try:
            item = await asyncio.shield(job.task)
            item.users += 1
            return item
        finally:
            job.waiters -= 1
            if not job.waiters:
                del self.pending[job.query]
                if job.url is not None:
                    del self.resolved[job.url]
                if not job.task.done():
                    job.task.cancel()
                    await asyncio.gather(job.task, return_exceptions=True)
                if not job.task.cancelled() and job.task.exception() is None:
                    job.task.result().release()

    async def _prepare(self, query: str, music) -> Instrumental:
        queued = time.monotonic()
        async with self.heavy_jobs:
            started = time.monotonic()
            log.info("Karaoke queue wait %.3fs", started - queued)
            # An earlier search may have filled the cache while we waited.
            cached = self.cache.acquire(query)
            if cached is not None:
                return cached
            try:
                info = await music.lookup_media(extract_info, query)
            except (DownloadError, ValueError) as error:
                raise PreparationError("Couldn't resolve a playable song. Try a single song link or another source.") from error
            _check_duration(info, self.max_seconds)
            url = info["webpage_url"]
            cached = self.cache.acquire(url)
            if cached is not None:
                return cached
            existing = self.resolved.get(url)
            if existing is None:
                job = self.pending[query]
                job.url = url
                self.resolved[url] = job
                try:
                    item = await prepare_audio(info, music.lookup_media, self.max_seconds)
                except (DownloadError, ValueError) as error:
                    raise PreparationError("Couldn't refresh the audio link. Try another source.") from error
                finally:
                    log.info("Karaoke preparation took %.3fs", time.monotonic() - started)
                self.cache.remember(item)
                return item
        # Different searches resolved to the same song. Don't occupy a worker waiting for it.
        return await self._acquire(existing)

    @app_commands.command(name="karaoke", description="Play a song without vocals, with lyrics")
    @app_commands.describe(query="Type to find a song, or paste a single song link")
    @app_commands.autocomplete(query=suggest_songs)
    @app_commands.guild_only()
    async def karaoke(self, interaction: discord.Interaction, query: str) -> None:
        music = self.bot.get_cog("Music")
        if music is None:
            return await interaction.response.send_message("Music is unavailable.", ephemeral=True)
        await self._karaoke(interaction, query, music)

    async def _karaoke(self, interaction: discord.Interaction, query: str, music) -> None:
        guild = interaction.guild
        if not self.bot.features.enabled(guild.id, "karaoke"):
            return await interaction.response.send_message("Karaoke is disabled in this server.", ephemeral=True)
        voice = getattr(interaction.user, "voice", None)
        if not voice or not voice.channel:
            return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
        active_voice = guild.voice_client
        if active_voice and active_voice.channel != voice.channel:
            return await self.bot.messages.reply(
                interaction, "Join my voice channel to prepare karaoke.", ephemeral=True,
            )
        query = query.strip()
        try:
            validate_query(query)
        except ValueError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        if is_playlist_url(query):
            return await interaction.response.send_message(
                "Use a single song, not a playlist.", ephemeral=True,
            )
        if guild.id in self.preparations:
            return await interaction.response.send_message("Already preparing karaoke. Please wait.", ephemeral=True)
        if not await music.admit_request(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Another request may have entered during defer. Only reserve space after admission.
        if guild.id in self.preparations:
            return await music.fail(interaction, "Already preparing karaoke. Please wait.")
        async with music.preparing_track(guild):
            await self._prepare_request(interaction, query, music, voice.channel)

    async def _prepare_request(self, interaction, query: str, music, channel) -> None:
        guild = interaction.guild
        task = asyncio.current_task()
        state = music.state(guild)
        self.preparations[guild.id] = task
        state.karaoke_request = (channel, task)
        instrumental = None
        session = None
        accepted = False
        progress = PreparationProgress(interaction)
        try:
            instrumental = await self.prepare_instrumental(query, music, progress)
            info = instrumental.info
            if not self.bot.features.enabled(guild.id, "karaoke"):
                raise PreparationError("Karaoke was disabled while this track was being prepared.")
            title = str(info.get("title") or "Karaoke")
            session = KaraokeSession(instrumental, interaction, title, info)
            instrumental = None  # The session now owns the cache lease, if any.
            await session.publish()
            track = Track(
                title=title, webpage_url=info["webpage_url"], duration=info.get("duration"),
                requester=interaction.user.mention, karaoke=session, lyrics=session,
            )
            accepted = await music.enqueue_prepared(interaction, track)
        except asyncio.CancelledError:
            log.info("Karaoke request cancelled")
            try:
                await music.fail(interaction, "Karaoke preparation cancelled.")
            except discord.HTTPException:
                pass
            raise
        except (PreparationError, PublicMessageError) as error:
            log.warning("Karaoke request failed: %s", type(error).__name__)
            await music.fail(interaction, str(error))
        except discord.HTTPException as error:
            log.warning("Karaoke Discord operation failed (HTTP %s)", error.status)
            try:
                await music.fail(interaction, "Couldn't send karaoke messages or join voice. Check the bot's Send Messages, Embed Links, Connect and Speak permissions.")
            except discord.HTTPException:
                pass
        except Exception as error:
            log.error("Karaoke preparation failed: %s", type(error).__name__)
            await music.fail(interaction, "Couldn't prepare karaoke. Check the bot logs.")
        finally:
            if self.preparations.get(guild.id) is task:
                self.preparations.pop(guild.id, None)
            if state.karaoke_request and state.karaoke_request[1] is task:
                state.karaoke_request = None
            try:
                if session is not None and not session.enqueued:
                    await session.finish("Not queued")
            finally:
                if instrumental is not None:
                    instrumental.release()
                await progress.finish(accepted)
                if accepted and progress.message is None:
                    try:
                        await interaction.delete_original_response()
                    except discord.HTTPException:
                        pass

    async def on_feature_toggle(self, guild: discord.Guild, feature: str, enabled: bool) -> None:
        if feature == "karaoke" and not enabled:
            task = self.preparations.get(guild.id)
            if task and task is not asyncio.current_task():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def cog_unload(self) -> None:
        tasks = list(self.preparations.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.cache.clear()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Karaoke(bot))
