"""JSON-lines media service for the Rust bot. No Discord client or gateway."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import struct
import sys
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from yt_dlp.utils import DownloadError

from cogs import audio

MAX_LINE = 1024 * 1024
MAX_REQUESTS = 64


class MediaError(Exception):
    """Only these messages and the karaoke helper's public errors may cross IPC."""


SIGN_IN = "YouTube requires sign-in for this recording. Use `/play` to choose another version or source."


def challenged(error: BaseException | None) -> bool:
    return isinstance(error, DownloadError) and any(
        marker in str(error).lower() for marker in ("sign in to confirm", "youtube session unavailable")
    )


def _status(error: Exception) -> int | None:
    if isinstance(error, audio.StreamUnavailable):
        return error.status
    if isinstance(error, DownloadError):
        match = re.search(r"\bHTTP Error ([45]\d\d)\b", str(error), re.IGNORECASE)
        if match:
            return int(match[1])
    return None


def _temporary(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, ConnectionResetError, ConnectionAbortedError)):
        return True
    if not isinstance(error, DownloadError) or challenged(error):
        return False
    status = _status(error)
    if status:
        return status in {408, 500, 502, 503, 504}
    return any(marker in str(error).lower() for marker in (
        "timed out", "connection reset by peer", "temporary failure in name resolution",
        "remote end closed connection without response",
    ))


async def _lookup(lookup, function, query):
    # Retry only initial lookups. Format refreshes already have their own budget.
    try:
        return await lookup(function, query)
    except (DownloadError, OSError) as error:
        if not _temporary(error):
            raise
    await asyncio.sleep(0.5)
    return await lookup(function, query)


def failure(error: Exception) -> str:
    if challenged(error) or challenged(error.__cause__):
        return SIGN_IN
    if isinstance(error, MediaError):
        return str(error)
    status = _status(error)
    if status == 429:
        return "The provider is rate limiting requests. Wait before trying again."
    if status in {401, 403, 404, 410, 451}:
        return f"The provider refused or removed this recording (HTTP {status}). Choose another source."
    if _temporary(error) or (status and status >= 500):
        return "The media provider isn't responding. Try again shortly."
    if isinstance(error, audio.StreamUnavailable):
        return "The provider returned no playable audio. Choose another version or source."
    if isinstance(error, DownloadError):
        message = str(error).lower()
        if any(marker in message for marker in ("video unavailable", "private video", "not available in your country")):
            return "This recording is unavailable here. Choose another version or source."
        if "requested format is not available" in message:
            return "The provider has no supported audio format for this recording."
    if isinstance(error, ValueError) and str(error) in {"No results found.", "No songs found in that playlist."}:
        return str(error)
    return "Couldn't load that song or playlist. Try a different search or source."


def validate(query: str) -> None:
    try:
        audio.validate_query(query)
    except ValueError:
        raise MediaError("Enter a song name or a public HTTP or HTTPS link without credentials.") from None


def metadata(info: dict, link: str) -> dict:
    # Never serialize the extractor result itself: it contains headers and signed formats.
    duration = info.get("duration")
    seconds = None
    if isinstance(duration, (int, float)) and math.isfinite(duration) and 0 < duration < 2**63:
        seconds = max(1, round(duration))
    return {
        "title": str(info.get("title") or "Unknown"), "webpage_url": link, "duration": seconds,
        "artist": str(info["artist"]) if info.get("artist") else None,
        "track": str(info["track"]) if info.get("track") else None,
    }


def respond(output, request_id: int, *, result=None, error=None) -> None:
    line = json.dumps({"id": request_id, "result": result, "error": error},
                      ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(line) >= MAX_LINE:
        raise MediaError("The media provider returned too much data. Try another source.")
    output.write(line + b"\n")
    output.flush()


def pump(output, source, packet: bytes) -> None:
    # Songbird's DCA1 reader accepts the same 20 ms Opus frames as discord.py.
    header = json.dumps({
        "dca": {"version": 1, "tool": {"name": "media_worker", "version": "1"}},
        "opus": {"mode": "music", "sample_rate": 48000, "frame_size": 960, "vbr": True, "channels": 2},
    }).encode()
    output.write(b"DCA1" + struct.pack("<I", len(header)) + header)
    while packet:
        output.write(struct.pack("<h", len(packet)))
        output.write(packet)
        output.flush()
        packet = source.read()


async def _open(query: str, offset: int):
    validate(query)
    info = await _lookup(asyncio.to_thread, audio.extract_info, query)
    challenge = False

    async def lookup(function, *args):
        nonlocal challenge
        try:
            return await asyncio.to_thread(function, *args)
        except DownloadError as error:
            challenge |= challenged(error)
            if challenge and not audio.YOUTUBE_COOKIE_FILE:
                raise MediaError(SIGN_IN) from None
            raise

    try:
        source, packet = await audio.open_stream(info, lookup, offset=offset)
    except audio.StreamUnavailable:
        if challenge:
            raise MediaError(SIGN_IN) from None
        raise
    return info, source, packet


async def stream(output, request: dict) -> None:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()

    def disconnected():
        # Closing stdin cancels even a stalled FFmpeg read or a paused full pipe.
        if not os.read(sys.stdin.fileno(), 1):
            loop.call_soon_threadsafe(task.cancel)

    threading.Thread(target=disconnected, daemon=True).start()
    query = request["query"].strip()
    try:
        info, source, packet = await _open(query, request["offset"])
    except Exception as error:
        if isinstance(error, audio.discord.ClientException):
            error = MediaError("Couldn't start FFmpeg. Ask the bot owner to check FFmpeg and libopus.")
        respond(output, request["id"], error=failure(error))
        return
    try:
        respond(output, request["id"], result=metadata(info, info.get("webpage_url") or query))
        await asyncio.to_thread(pump, output, source, packet)
    finally:
        source.cleanup()


async def prepare_local(key: str, path: Path, max_seconds: int):
    """Use only catalog paths supplied separately by Rust, never a submitted query."""
    from cogs import karaoke

    rate = karaoke.PCM_RATE
    limit = rate * max_seconds
    temporary = tempfile.TemporaryDirectory(prefix="discord-karaoke-")
    target = Path(temporary.name) / "instrumental.opus"
    ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1"]
    try:
        with tempfile.TemporaryDirectory(dir=temporary.name) as work:
            root = Path(work)
            wav = root / "input.wav"
            await karaoke.run_process([
                *ffmpeg, "-xerror", "-protocol_whitelist", "file", "-format_whitelist",
                "aac,aiff,caf,flac,mov,matroska,mp3,ogg,wav", "-i", str(path),
                "-vn", "-map_metadata", "-1", "-map_chapters", "-1",
                "-af", f"aresample={rate},atrim=end_sample={limit + 1}", "-ac", "2", "-c:a", "pcm_s16le",
                "-fs", str(limit * 4 + 65536), str(wav),
            ], root, "decode")
            with wave.open(str(wav), "rb") as pcm:
                frames = pcm.getnframes()
            if frames > limit:
                raise MediaError(f"Karaoke songs can't be longer than {max_seconds} seconds.")
            if not frames:
                raise MediaError("The selected library track contains no audio.")
            await karaoke.run_process([
                sys.executable, str(Path(__file__).with_name("karaoke_worker.py")), str(root / "stems"), str(wav),
            ], root, "separation")
            instrumental = root / "stems" / "no_vocals.wav"
            if not instrumental.is_file() or instrumental.stat().st_size <= 44:
                raise MediaError("Separation finished without a usable instrumental. No original audio was queued.")
            await karaoke.run_process([
                *ffmpeg, "-i", str(instrumental), "-vn", "-c:a", "libopus", "-ar", "48000", "-ac", "2",
                "-b:a", "128k", "-frame_duration", "20", str(target),
            ], root, "ffmpeg")
        info = {"webpage_url": key, "title": path.stem, "duration": max(1, round(frames / rate))}
        return karaoke.Instrumental(info, temporary, target)
    except BaseException:
        temporary.cleanup()
        raise


class Worker:
    def __init__(self, output):
        from cogs import karaoke, song_search

        self.output = output
        self.songs = song_search.SongSearch()
        self.karaoke = karaoke.Karaoke(None)
        self.lookups = ThreadPoolExecutor(max_workers=4, thread_name_prefix="media")
        self.tasks: dict[int, asyncio.Task] = {}
        self.leases: dict[int, karaoke.Instrumental] = {}

    async def lookup_media(self, function, *args):
        return await asyncio.get_running_loop().run_in_executor(self.lookups, function, *args)

    async def local_job(self, key: str, path: Path):
        async with self.karaoke.heavy_jobs:
            item = await prepare_local(key, path, self.karaoke.max_seconds)
            self.karaoke.cache.remember(item)
            return item

    async def instrumental(self, query: str, local: str | None):
        from cogs.karaoke import _Preparation

        if local is not None:
            path = Path(local)
            if not path.is_absolute() or path.is_symlink() or not path.is_file():
                raise MediaError("That library track is no longer available.")
            stat = path.stat()
            key = f"\0{query}:{stat.st_mtime_ns}:{stat.st_size}"
        else:
            validate(query)
            if audio.is_playlist_url(query):
                raise MediaError("Use a single song, not a playlist.")
            key = query

        # Reuse the cog's canonical-URL coalescing, waiter cancellation and cache leases.
        engine = self.karaoke
        item = engine.cache.acquire(key)
        if item is not None:
            return item
        job = engine.resolved.get(key) or engine.pending.get(key)
        if job is None:
            prepare = self.local_job(key, path) if local is not None else engine._prepare(key, self)
            job = engine.pending[key] = _Preparation(key, asyncio.create_task(prepare))
        return await engine._acquire(job)

    async def dispatch(self, request: dict):
        op = request["op"]
        if op == "ping":
            return True
        if op == "lyrics":
            from cogs.lyrics import lookup_lyrics

            lyrics = await lookup_lyrics(request["info"])
            return {"synced": lyrics.synced, "plain": lyrics.plain, "status": lyrics.status}
        query = request["query"].strip()
        if op == "search":
            interaction = SimpleNamespace(id=request["id"], user=SimpleNamespace(id=request["user"]))
            choices = await self.songs.choices(interaction, query)
            return [{"name": choice.name, "value": choice.value} for choice in choices]
        if op == "recent":
            recent = self.songs.recent.get(query)
            return metadata({"title": recent[0], "duration": recent[1]}, query) if recent else None
        if op == "playlist":
            validate(query)
            if not audio.is_playlist_url(query):
                return None
            _, entries = await _lookup(self.lookup_media, audio.extract_playlist, query)
            tracks = []
            for entry in entries[:audio.MAX_PLAYLIST]:
                link = entry.get("webpage_url") or entry.get("url")
                if not link or entry.get("title") in audio.UNAVAILABLE_TITLES:
                    continue
                try:
                    audio.validate_query(link)
                except ValueError:
                    continue
                tracks.append(metadata(entry, link))
            if not tracks:
                raise MediaError("Couldn't find any playable songs in that playlist.")
            return tracks
        if op == "instrumental":
            local = request.get("local")
            item = await self.instrumental(query, local)
            self.leases[request["id"]] = item
            link = query if local is not None else item.info["webpage_url"]
            return {"info": metadata(item.info, link), "path": item.audio_path}
        raise MediaError("Unsupported media request.")

    def release(self, request_id: int) -> None:
        item = self.leases.pop(request_id, None)
        if item is not None:
            item.release()

    async def execute(self, request: dict) -> None:
        from cogs.karaoke import PreparationError

        request_id = request["id"]
        try:
            result = await self.dispatch(request)
            respond(self.output, request_id, result=result)
        except Exception as error:
            self.release(request_id)
            message = failure(error)
            if isinstance(error, PreparationError) and not challenged(error.__cause__):
                message = str(error)
            respond(self.output, request_id, error=message)

    async def serve(self) -> None:
        try:
            while line := await asyncio.to_thread(sys.stdin.buffer.readline, MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    break
                request = json.loads(line)
                request_id = request["id"]
                if request["op"] == "cancel":
                    if task := self.tasks.get(request_id):
                        task.cancel()
                    self.release(request_id)
                elif len(self.tasks) >= MAX_REQUESTS:
                    respond(self.output, request_id, error="Media is busy. Please try again shortly.")
                else:
                    task = self.tasks[request_id] = asyncio.create_task(self.execute(request))
                    task.add_done_callback(lambda _, key=request_id: self.tasks.pop(key, None))
        finally:
            tasks = list(self.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for key in list(self.leases):
                self.release(key)
            self.karaoke.cache.clear()
            self.lookups.shutdown(wait=False, cancel_futures=True)
            self.songs.close()


def main() -> None:
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    logging.disable(logging.CRITICAL)
    if sys.argv[1:] == ["stream"]:
        request = json.loads(sys.stdin.buffer.readline(MAX_LINE + 1))
        try:
            asyncio.run(stream(output, request))
        except (asyncio.CancelledError, BrokenPipeError):
            pass
    else:
        asyncio.run(Worker(output).serve())


if __name__ == "__main__":
    main()
