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
from collections import OrderedDict
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from yt_dlp.utils import DownloadError
from cogs.lyrics import LyricsSession
from cogs.messages import PublicMessageError
from cogs.audio import extract_info, is_playlist_url, stream_candidates, stream_input_options
from cogs.player import Track

log = logging.getLogger("musicbot.karaoke")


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
    """No duration cap; drain output to disk and reap the entire child tree on cancellation."""
    output_path = root / f"{stage}.log"
    flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with output_path.open("wb") as output:
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *args, stdout=output, stderr=asyncio.subprocess.STDOUT,
            cwd=Path(__file__).resolve().parents[1], **flags,
        ))
        process = None
        try:
            process = await asyncio.shield(spawn)
            code = await process.wait()
        except asyncio.CancelledError:
            # Shield process creation too: cancellation between spawn and assignment must not orphan it.
            while not spawn.done():
                try:
                    await asyncio.shield(spawn)
                except asyncio.CancelledError:
                    continue
            process = process or spawn.result()
            cleanup = asyncio.create_task(terminate_process(process))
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
        if stage == "decode":
            # Don't expose signed input URLs in the service log.
            raise DecodeError("Couldn't read audio from the selected song. No track was queued.")
        with output_path.open("rb") as output:
            output.seek(0, 2)
            output.seek(max(0, output.tell() - 5000))
            details = output.read().decode("utf-8", errors="replace")
        log.error("Karaoke %s failed (exit %s): %s", stage, code, details)
        if stage == "separation":
            raise PreparationError(
                "Instrumental separation failed. Use the documented environment for KARAOKE_BACKEND "
                "with matching PyTorch and audio dependencies, and ensure FFmpeg is on PATH. "
                "The first run downloads model weights and needs internet access "
                "and free disk/RAM. Check KARAOKE_DEVICE and the console for the actual backend error; "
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


async def prepare_audio(info: dict, lookup) -> Instrumental:
    temporary = tempfile.TemporaryDirectory(prefix="discord-karaoke-")
    audio_path = Path(temporary.name) / "instrumental.opus"
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1"]
    try:
        with tempfile.TemporaryDirectory(dir=temporary.name) as work:
            root = Path(work)
            wav = root / "input.wav"
            async for fmt in stream_candidates(info, lookup):
                try:
                    await run_process([
                        *ffmpeg, "-xerror", *stream_input_options(fmt), "-i", fmt["url"],
                        "-vn", "-ar", "44100", "-ac", "2", str(wav),
                    ], root, "decode")
                except DecodeError:
                    continue
                if wav.stat().st_size > 100:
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
        metadata = {key: info.get(key) for key in ("webpage_url", "title", "duration", "artist", "track")}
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

    async def update(self, text: str) -> None:
        messages = self.interaction.client.messages
        if self.message is None:
            self.message = await messages.send(self.interaction.channel, text)
            try:
                await self.interaction.delete_original_response()
            except discord.HTTPException:
                pass
        else:
            self.message = await messages.edit(self.message, text)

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
            log.warning("Couldn't finalize karaoke preparation progress", exc_info=True)


class Karaoke(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.preparations: dict[int, asyncio.Task] = {}
        self.heavy_jobs = asyncio.Semaphore(1)
        cache_mb = int(os.getenv("KARAOKE_CACHE_MB") or "256")
        if cache_mb < 0:
            raise ValueError("KARAOKE_CACHE_MB must be a non-negative integer.")
        self.cache = InstrumentalCache(cache_mb * 1024 * 1024)

    async def local_instrumental(self, query: str, progress: PreparationProgress, music) -> Instrumental:
        cached = self.cache.acquire(query)
        if cached is not None:
            return cached
        await progress.update("Waiting to prepare the instrumental...")
        async with self.heavy_jobs:
            # Resolve at the front of the queue so the media URL is fresh.
            try:
                info = await music.lookup_media(extract_info, query)
            except (DownloadError, ValueError) as error:
                raise PreparationError("Couldn't resolve a playable song. Try a single song link or another source.") from error
            if info.get("is_live") or info.get("is_upcoming") or info.get("live_status") in {"is_live", "is_upcoming"}:
                raise PreparationError("Live and upcoming streams can't be prepared as karaoke.")
            duration = info.get("duration")
            if duration is not None and (not math.isfinite(duration) or duration <= 0):
                raise PreparationError("Choose a finite song for karaoke.")
            cached = self.cache.acquire(info["webpage_url"])
            if cached is not None:
                return cached
            await progress.update("Removing vocals from the original track. This may take a few minutes.")
            try:
                item = await prepare_audio(info, music.lookup_media)
            except (DownloadError, ValueError) as error:
                raise PreparationError("Couldn't refresh the audio link. Try another source.") from error
            self.cache.remember(item)
            return item

    @app_commands.command(name="karaoke", description="Play a song without vocals, with lyrics")
    @app_commands.describe(query="Song link or search words (one song, not a playlist)")
    @app_commands.guild_only()
    async def karaoke(self, interaction: discord.Interaction, query: str) -> None:
        guild = interaction.guild
        music = self.bot.get_cog("Music")
        if music is None:
            return await interaction.response.send_message("Music is unavailable.", ephemeral=True)
        async with music.preparing_track(guild):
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
        if is_playlist_url(query):
            return await interaction.response.send_message(
                "Use a single song, not a playlist.", ephemeral=True,
            )
        if guild.id in self.preparations:
            return await interaction.response.send_message("Already preparing karaoke. Please wait.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        task = asyncio.current_task()
        # No await between the duplicate check and registration after defer: another request
        # may have entered during defer, so check once more before taking ownership.
        if guild.id in self.preparations:
            return await music.fail(interaction, "Already preparing karaoke. Please wait.")
        self.preparations[guild.id] = task
        instrumental = None
        session = None
        accepted = False
        progress = PreparationProgress(interaction)
        try:
            instrumental = await self.local_instrumental(query, progress, music)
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
            # Each subprocess has been killed/reaped by run_process before reaching this cleanup.
            try:
                await music.fail(interaction, "Karaoke preparation cancelled.")
            except discord.HTTPException:
                pass
            raise
        except (PreparationError, PublicMessageError) as error:
            await music.fail(interaction, str(error))
        except discord.HTTPException:
            log.exception("Karaoke Discord message/voice operation failed")
            try:
                await music.fail(interaction, "Couldn't send karaoke messages or join voice. Check the bot's Send Messages, Embed Links, Connect and Speak permissions.")
            except discord.HTTPException:
                pass
        except Exception:
            log.exception("Karaoke preparation failed")
            await music.fail(interaction, "Couldn't prepare karaoke. Check the bot logs.")
        finally:
            if self.preparations.get(guild.id) is task:
                self.preparations.pop(guild.id, None)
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
