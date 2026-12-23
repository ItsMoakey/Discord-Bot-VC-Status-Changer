import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from yt_dlp.utils import DownloadError

from cogs.audio import extract_info, single_video_url, stream_input_options
from cogs.karaoke import Instrumental, InstrumentalCache, Karaoke, PreparationError
from cogs.lyrics import Lyrics, LyricsSession
from cogs.music import Music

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
        self.bot = NS(features=NS(enabled=lambda *_: True), messages=NS(
            send=AsyncMock(return_value=object()), edit=AsyncMock(),
        ))
        self.karaoke = Karaoke(self.bot)
        self.addAsyncCleanup(self.karaoke.cog_unload)
        voice = NS(channel=object())
        self.interaction = NS(
            client=self.bot, channel=object(), guild=NS(id=1, voice_client=None),
            user=NS(voice=voice, mention="@singer"), response=NS(defer=AsyncMock(), send_message=AsyncMock()),
            delete_original_response=AsyncMock(),
        )
        self.music = NS(lookup_media=AsyncMock(), enqueue_prepared=AsyncMock(return_value=False), fail=AsyncMock())

    async def test_live_media_never_reaches_separation(self):
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE, is_live=True)
        await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        self.music.enqueue_prepared.assert_not_awaited()
        self.assertIn("Live", self.music.fail.await_args.args[1])

    async def test_shared_source_separated_once_then_reused_by_url(self):
        resolved = {**video(ORIGINAL, TITLE), "url": STREAM, "http_headers": {"User-Agent": "test"}}
        self.music.lookup_media.return_value = resolved
        item = file_for(ORIGINAL)
        self.addCleanup(item.temporary.cleanup)
        with (patch("cogs.karaoke.prepare_audio", new=AsyncMock(return_value=item)) as prepare,
              patch("cogs.lyrics.lookup_lyrics", new=AsyncMock(return_value=Lyrics()))):
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
            async with self.karaoke.heavy_jobs:
                await asyncio.wait_for(self.karaoke._karaoke(self.interaction, ORIGINAL, self.music), 1)
        self.music.lookup_media.assert_awaited_once_with(extract_info, TITLE)
        prepare.assert_awaited_once_with(resolved, self.music.lookup_media)
        self.assertEqual(self.music.enqueue_prepared.await_count, 2)

    async def test_failed_separation_never_queues_original(self):
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE)
        with patch("cogs.karaoke.prepare_audio", new=AsyncMock(side_effect=PreparationError("failed"))):
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once_with(self.interaction, "failed")

    async def test_blocked_source_does_not_start_separation(self):
        self.music.lookup_media.side_effect = DownloadError("Sign in")
        with patch("cogs.karaoke.prepare_audio", new=AsyncMock()) as prepare:
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        prepare.assert_not_awaited()
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once()

    async def test_playlist_rejected_before_lookup(self):
        await self.karaoke._karaoke(self.interaction, "https://www.youtube.com/playlist?list=PLexample", self.music)
        self.music.lookup_media.assert_not_awaited()
        self.music.enqueue_prepared.assert_not_awaited()

    async def test_opus_clock_uses_audio_packets_and_resets_on_loop(self):
        session = LyricsSession(self.bot, object(), TITLE, Lyrics([(0, "start"), (1, "next")]))
        self.addAsyncCleanup(session.finish)
        packets = iter([b"OpusHead", b"OpusTags", b"opus"] + [b"frame"] * 49)
        first = session.wrap_source(NS(read=lambda: next(packets), cleanup=lambda: None))
        self.assertEqual(first.read(), b"opus")
        for _ in range(48):
            first.read()
        self.assertEqual(session.lyric_index(), 0)
        first.read()
        self.assertEqual(session.lyric_index(), 1)
        looped = session.wrap_source(NS(read=lambda: b"", cleanup=lambda: None))
        looped.read()
        self.assertEqual(session.frames, 0)
        self.assertEqual(session.lyric_index(), 0)

    async def test_cancelled_lookup_keeps_capacity_until_thread_exits(self):
        music = NS(media_jobs=asyncio.Semaphore(1))
        entered, unblocked = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def blocking_lookup():
            loop.call_soon_threadsafe(entered.set)
            unblocked.wait(2)

        task = asyncio.create_task(Music.lookup_media(music, blocking_lookup))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(music.media_jobs.locked())
        finally:
            unblocked.set()
        self.assertEqual(await asyncio.wait_for(Music.lookup_media(music, lambda: "ok"), 1), "ok")


if __name__ == "__main__":
    unittest.main()
