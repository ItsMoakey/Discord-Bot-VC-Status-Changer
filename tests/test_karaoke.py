import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from yt_dlp.utils import DownloadError

from cogs import karaoke_search as search
from cogs.karaoke import Instrumental, InstrumentalCache, Karaoke
from cogs.lyrics import Lyrics, LyricsSession
from cogs.music import Music, single_video_url

ORIGINAL = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
WRONG = "https://www.youtube.com/watch?v=BBBBBBBBBBB"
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
    def setUp(self):
        self.source = video(ORIGINAL, TITLE + " (Official Video)")
        self.candidate = video(MATCH, "Bohemian Rhapsody - Queen (Karaoke Version with Lyrics)")

    def test_only_resolves_matching_finite_instrumental(self):
        alternatives = [
            video(WRONG, "Queen - Somebody to Love (Karaoke)"),
            video(WRONG, TITLE + " (Karaoke with backing vocals)"),
            video(WRONG, TITLE + " (Karaoke)", duration=100),
            video(WRONG, TITLE + " (Karaoke)", is_live=True),
            self.candidate,
        ]
        with (patch.object(search, "flat_search", side_effect=[[self.source], alternatives]),
              patch.object(search, "extract_info", return_value={**self.candidate, "url": STREAM}) as extract):
            original, found = search.discover_karaoke("queen bohemian rhapsody")
        self.assertEqual(original["webpage_url"], ORIGINAL)
        self.assertEqual(found["webpage_url"], MATCH)
        self.assertEqual(found["url"], STREAM)
        extract.assert_called_once_with(MATCH, lookup_opts=search.LOOKUP_OPTS)

    def test_unplayable_match_falls_back_to_original(self):
        with (patch.object(search, "source_info", return_value=self.source),
              patch.object(search, "flat_search", return_value=[self.candidate]),
              patch.object(search, "extract_info", side_effect=DownloadError("video unavailable"))):
            original, found = search.discover_karaoke(ORIGINAL)
        self.assertEqual(original["webpage_url"], ORIGINAL)
        self.assertIsNone(found)

    def test_existing_karaoke_link_skips_candidate_search(self):
        with (patch.object(search, "source_info", return_value=self.candidate),
              patch.object(search, "flat_search") as flat,
              patch.object(search, "extract_info", return_value={**self.candidate, "url": STREAM})):
            _, found = search.discover_karaoke(MATCH)
        self.assertEqual(found["url"], STREAM)
        flat.assert_not_called()

    def test_live_original_does_not_search_or_separate(self):
        with (patch.object(search, "source_info", return_value={**self.source, "is_upcoming": True}),
              patch.object(search, "flat_search") as flat):
            with self.assertRaisesRegex(search.PreparationError, "Live streams"):
                search.discover_karaoke(ORIGINAL)
        flat.assert_not_called()

    def test_watch_link_with_list_stays_a_video(self):
        self.assertEqual(single_video_url(ORIGINAL + "&list=PLexample"), ORIGINAL)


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

    async def test_stream_match_bypasses_busy_separator(self):
        self.music.lookup_media.return_value = (None, {**video(MATCH, TITLE), "url": STREAM})
        async with self.karaoke.heavy_jobs:
            with patch("cogs.lyrics.lookup_lyrics", new=AsyncMock(return_value=Lyrics())):
                await asyncio.wait_for(self.karaoke._karaoke(self.interaction, TITLE, self.music), 1)
        _, track, stream = self.music.enqueue_prepared.await_args.args
        self.assertTrue(track.karaoke)
        self.assertEqual(track.webpage_url, MATCH)
        self.assertEqual(stream, STREAM)

    async def test_no_match_separates_once_then_uses_cache(self):
        self.music.lookup_media.return_value = (video(ORIGINAL, TITLE), None)
        item = file_for(ORIGINAL)
        self.addCleanup(item.temporary.cleanup)
        with (patch("cogs.karaoke.prepare_audio", new=AsyncMock(return_value=item)) as prepare,
              patch("cogs.lyrics.lookup_lyrics", new=AsyncMock(return_value=Lyrics()))):
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
            async with self.karaoke.heavy_jobs:
                await asyncio.wait_for(self.karaoke._karaoke(self.interaction, TITLE, self.music), 1)
        prepare.assert_awaited_once_with(ORIGINAL)
        self.assertEqual(self.music.enqueue_prepared.await_count, 2)
        self.assertTrue(all(call.args[2] is None for call in self.music.enqueue_prepared.await_args_list))

    async def test_failed_separation_never_queues_original(self):
        self.music.lookup_media.return_value = (video(ORIGINAL, TITLE), None)
        with patch("cogs.karaoke.prepare_audio", new=AsyncMock(side_effect=search.PreparationError("failed"))):
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once_with(self.interaction, "failed")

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
