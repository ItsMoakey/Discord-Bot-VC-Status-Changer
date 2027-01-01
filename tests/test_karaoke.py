import asyncio
import os
import shutil
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from yt_dlp.utils import DownloadError

from cogs.audio import extract_info, single_video_url, stream_input_options
from cogs.karaoke import Instrumental, InstrumentalCache, Karaoke, PreparationError, prepare_audio, run_process

ORIGINAL = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
MATCH = "https://www.youtube.com/watch?v=CCCCCCCCCCC"
STREAM = "https://example.test/stream"
TITLE = "Queen - Bohemian Rhapsody"


def video(link, title, duration=355, **extra):
    return {"webpage_url": link, "url": link, "title": title, "duration": duration, **extra}


def file_for(link):
    temporary = tempfile.TemporaryDirectory()
    path = Path(temporary.name) / "instrumental.opus"
    path.write_bytes(b"contents")
    return Instrumental({"webpage_url": link, "title": TITLE, "duration": 355}, temporary, path)


class SearchTests(unittest.TestCase):
    def test_watch_link_with_list_stays_a_video(self):
        self.assertEqual(single_video_url(ORIGINAL + "&list=PLexample"), ORIGINAL)
    def test_ffmpeg_headers_preserve_yt_dlp_request_headers(self):
        args = stream_input_options({"http_headers": {
            "User-Agent": "Example Agent",
            "Referer": "https://www.youtube.com/",
        }})
        self.assertEqual(args[-2], "-headers")
        self.assertEqual(
            args[-1],
            "User-Agent: Example Agent\r\nReferer: https://www.youtube.com/\r\n",
        )



class CacheTests(unittest.TestCase):
    def test_evicting_audio_does_not_remove_it_while_a_guild_uses_it(self):
        first, second = file_for(ORIGINAL), file_for(MATCH)
        self.addCleanup(first.temporary.cleanup)
        self.addCleanup(second.temporary.cleanup)
        cache = InstrumentalCache(first.size)
        cache.remember(first)
        first.release()
        playing = cache.acquire(ORIGINAL)
        cache.remember(second)
        self.assertIsNone(cache.acquire(ORIGINAL))
        self.assertTrue(Path(playing.audio_path).exists())
        playing.release()
        self.assertFalse(Path(playing.audio_path).exists())
        second.release()
        cache.clear()
        self.assertFalse(Path(second.audio_path).exists())

    def test_zero_cache_releases_track_after_last_use(self):
        item = file_for(ORIGINAL)
        self.addCleanup(item.temporary.cleanup)
        cache = InstrumentalCache(0)
        cache.remember(item)
        item.release()
        self.assertFalse(Path(item.audio_path).exists())


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, KARAOKE_MAX_SECONDS="", KARAOKE_CONCURRENCY="", KARAOKE_CACHE_MB="256"))
        self.karaoke = Karaoke()
        self.addCleanup(self.karaoke.cache.clear)
        self.music = NS(lookup_media=AsyncMock())

    async def test_unsafe_extracted_stream_is_not_passed_to_ffmpeg(self):
        info = dict(video(ORIGINAL, TITLE), url="http://127.0.0.1/media")
        self.music.lookup_media.return_value = info
        with patch("cogs.karaoke.run_process") as run:
            with self.assertRaises(PreparationError):
                await self.karaoke.prepare_instrumental(TITLE, self.music)
        run.assert_not_awaited()

    async def test_long_metadata_rejected_before_decoding(self):
        with patch.dict(os.environ, KARAOKE_MAX_SECONDS="120"):
            karaoke = Karaoke()
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE, 120.1)
        with patch("cogs.karaoke.prepare_audio") as prepare:
            with self.assertRaisesRegex(PreparationError, "120 seconds"):
                await karaoke.prepare_instrumental(TITLE, self.music)
        prepare.assert_not_awaited()

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires FFmpeg")
    async def test_decode_caps_unknown_and_underreported_songs_without_queuing_a_clip(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "long.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(3 * 48000 * 2))

            async def decode(args, root, stage):
                self.assertEqual(stage, "decode", "An overlong track reached the separator")
                await run_process(args, root, stage)
                with wave.open(args[-1], "rb") as decoded:
                    seconds = decoded.getnframes() / decoded.getframerate()
                    self.assertGreater(seconds, 1)
                    self.assertLess(seconds, 2)

            with (patch("cogs.karaoke.validate_url"),
                  patch("cogs.karaoke.stream_input_options", return_value=[]),
                  patch("cogs.karaoke.run_process", side_effect=decode) as run):
                for duration in (None, 0.5):
                    info = dict(video(ORIGINAL, TITLE, duration), url=str(source))
                    with self.subTest(duration=duration), self.assertRaisesRegex(PreparationError, "longer"):
                        await prepare_audio(info, self.music.lookup_media, max_seconds=1)
                    self.assertFalse(run.await_args.args[1].parent.exists())

    async def test_concurrent_jobs_respect_default_and_configured_limits(self):
        self.music.lookup_media.side_effect = lambda _, query: video(query, TITLE)
        for setting, limit in (("", 2), ("1", 1)):
            with self.subTest(limit=limit), patch.dict(os.environ, KARAOKE_CONCURRENCY=setting):
                karaoke = Karaoke()
                self.addCleanup(karaoke.cache.clear)
                running = peak = 0
                full, release = asyncio.Event(), asyncio.Event()

                async def separate(info, lookup, seconds):
                    nonlocal running, peak
                    running += 1
                    peak = max(peak, running)
                    if running == limit:
                        full.set()
                    await release.wait()
                    running -= 1
                    return file_for(info["webpage_url"])

                with patch("cogs.karaoke.prepare_audio", side_effect=separate):
                    tasks = [
                        asyncio.create_task(karaoke.prepare_instrumental(query, self.music))
                        for query in (ORIGINAL, MATCH, STREAM)
                    ]
                    try:
                        await asyncio.wait_for(full.wait(), 1)
                    finally:
                        release.set()
                        for item in await asyncio.gather(*tasks):
                            item.release()
                    self.assertEqual(peak, limit)

    async def test_simultaneous_requests_lease_one_file_even_with_cache_disabled(self):
        self.karaoke.cache = InstrumentalCache(0)
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE)
        item = file_for(ORIGINAL)
        self.addCleanup(item.temporary.cleanup)
        with patch("cogs.karaoke.prepare_audio", return_value=item) as separate:
            first, second = await asyncio.gather(
                self.karaoke.prepare_instrumental(TITLE, self.music),
                self.karaoke.prepare_instrumental(TITLE, self.music),
            )
        separate.assert_awaited_once()
        first.release()
        self.assertTrue(Path(second.audio_path).is_file())
        second.release()
        self.assertFalse(Path(second.audio_path).exists())

    async def test_live_media_never_reaches_separation(self):
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE, is_live=True)
        with patch("cogs.karaoke.prepare_audio") as prepare:
            with self.assertRaises(PreparationError):
                await self.karaoke.prepare_instrumental(TITLE, self.music)
            prepare.assert_not_awaited()
