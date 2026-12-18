"""Optional karaoke separation, with cancellable preparation and LRCLIB lyrics."""

from __future__ import annotations

import asyncio
import json
import logging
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

from cogs.karaoke_search import PreparationError, discover_karaoke
from cogs.lyrics import LyricsSession
from cogs.messages import PublicMessageError
from cogs.music import Track, is_playlist_url

log = logging.getLogger("musicbot.karaoke")


# Use the same download defaults as music, but in a killable interpreter rather
# than a thread: cancellation must not leave a download writing into a deleted directory.
DOWNLOAD_WORKER = r'''
import json, math, sys
from pathlib import Path
import yt_dlp
from cogs.music import YDL_OPTS, single_video_url
root = Path(sys.argv[2])
def finite_song(info, *, incomplete=False):
    if info.get("is_live") or info.get("is_upcoming") or info.get("live_status") in {"is_live", "is_upcoming"}:
        return "Live streams and upcoming media cannot be prepared as karaoke."
    duration = info.get("duration")
    if isinstance(duration, (int, float)) and (not math.isfinite(duration) or duration <= 0):
        return "A finite song is required for karaoke."
options = {**YDL_OPTS, "noplaylist": True, "playlistend": 1,
           "outtmpl": str(root / "source.%(ext)s"),
           "overwrites": True, "match_filter": finite_song}
with yt_dlp.YoutubeDL(options) as ydl:
    info = ydl.extract_info(single_video_url(sys.argv[1]), download=False)
    if isinstance(info, dict) and "entries" in info:
        if info.get("extractor_key") != "YoutubeSearch":
            raise RuntimeError("Playlist links are unsupported; choose one song or enter search words.")
        entries = [entry for entry in info["entries"] or [] if entry]
        if len(entries) != 1:
            raise RuntimeError("No single song was found for this search.")
        info = entries[0]
    if not isinstance(info, dict) or info.get("_type", "video") != "video" or "entries" in info:
        raise RuntimeError("A single finite song is required; playlists are unsupported.")
    reason = finite_song(info)
    if reason:
        raise RuntimeError(reason)
    if not info.get("webpage_url"):
        raise RuntimeError("The selected song has no usable source link.")
    # Download the resolved format, without extracting the chosen search result again.
    ydl.process_info(info)
    audio = info.get("filepath") or ydl.prepare_filename(info)
    data = {key: info.get(key) for key in ("title", "track", "artist", "duration", "webpage_url")}
    data["download_path"] = audio
    (root / "metadata.json").write_text(json.dumps(data), encoding="utf-8")
'''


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
                if stage == "ffmpeg" else f"Could not start the {stage} worker. Check the bot's Python installation."
            ) from None
    if code:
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
        if stage == "ffmpeg":
            raise PreparationError("FFmpeg could not decode the source or encode the instrumental. Check that FFmpeg includes libopus and see the console error.")
        raise PreparationError(
            "Audio could not be downloaded. Use search words or one supported song link, not a playlist "
            "or live/upcoming stream. The media may be private, restricted, or unavailable; "
            "check the console and update yt-dlp if extraction is failing."
        )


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


async def prepare_audio(query: str) -> Instrumental:
    temporary = tempfile.TemporaryDirectory(prefix="discord-karaoke-")
    audio_path = Path(temporary.name) / "instrumental.opus"
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1"]
    try:
        with tempfile.TemporaryDirectory(dir=temporary.name) as work:
            root = Path(work)
            await run_process([sys.executable, "-c", DOWNLOAD_WORKER, query, work], root, "download")
            info = json.loads((root / "metadata.json").read_text(encoding="utf-8"))
            source = Path(info.pop("download_path")).resolve()
            if not source.is_relative_to(root.resolve()) or not source.is_file():
                raise PreparationError("The download did not produce a usable local audio file.")
            wav = root / "input.wav"
            await run_process([*ffmpeg, "-i", str(source), "-vn", "-ar", "44100", "-ac", "2", str(wav)], root, "ffmpeg")
            source.unlink()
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
        return Instrumental(info, temporary, audio_path)
    except BaseException:
        temporary.cleanup()
        raise


class KaraokeSession(LyricsSession):
    """Prepared instrumental resources, with the shared optional lyrics display."""

    def __init__(self, instrumental: Instrumental | None, interaction, title: str, info: dict):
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

    async def local_instrumental(self, query: str, progress: PreparationProgress) -> Instrumental:
        cached = self.cache.acquire(query)
        if cached is not None:
            return cached
        await progress.update("No matching YouTube karaoke track found. Waiting to remove vocals...")
        async with self.heavy_jobs:
            cached = self.cache.acquire(query)
            if cached is not None:
                return cached
            await progress.update("Removing vocals from the original track. This may take a few minutes.")
            item = await prepare_audio(query)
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
            original, info = await music.lookup_media(discover_karaoke, query)
            if not self.bot.features.enabled(guild.id, "karaoke"):
                raise PreparationError("Karaoke was disabled while this track was being prepared.")
            if info is None:
                source = original.get("webpage_url") if original else None
                instrumental = await self.local_instrumental(source or query, progress)
                info = instrumental.info
            if not self.bot.features.enabled(guild.id, "karaoke"):
                raise PreparationError("Karaoke was disabled while this track was being prepared.")
            title = str(info.get("title") or "Karaoke")
            stream_url = info.pop("url", None)
            session = KaraokeSession(instrumental, interaction, title, info)
            instrumental = None  # The session now owns the cache lease, if any.
            await session.publish()
            track = Track(
                title=title, webpage_url=info["webpage_url"], duration=info.get("duration"),
                requester=interaction.user.mention, karaoke=session, lyrics=session,
            )
            accepted = await music.enqueue_prepared(interaction, track, stream_url)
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
