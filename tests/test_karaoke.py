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
        self.enterContext(patch.dict(os.environ, KARAOKE_MAX_SECONDS="", KARAOKE_CONCURRENCY="", KARAOKE_CACHE_MB="256"))
        self.karaoke = Karaoke(self.bot)
        self.addAsyncCleanup(self.karaoke.cog_unload)
        voice = NS(channel=object())
        self.interaction = NS(
            client=self.bot, channel=object(), guild=NS(id=1, voice_client=None),
            user=NS(voice=voice, mention="@singer"), response=NS(defer=AsyncMock(), send_message=AsyncMock()),
            delete_original_response=AsyncMock(),
        )
        self.enterContext(patch("cogs.music.REQUEST_COOLDOWN", 0))
        self.music = Music(self.bot)
        self.bot.get_cog = lambda name: self.music
        self.music.admit_request = AsyncMock(wraps=self.music.admit_request)
        self.music.lookup_media = AsyncMock()
        self.music.enqueue_prepared = AsyncMock(return_value=False)
        self.music.fail = AsyncMock()

    async def test_admission_denied_before_deferral_or_preparation(self):
        self.music.admit_request.return_value = False
        await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        self.interaction.response.defer.assert_not_awaited()
        self.music.lookup_media.assert_not_awaited()
        self.bot.messages.send.assert_not_awaited()

    async def test_unsafe_query_cannot_reuse_a_cached_file(self):
        url = "http://127.0.0.1/audio"
        item = file_for(url)
        self.karaoke.cache.remember(item)
        item.release()
        await self.karaoke._karaoke(self.interaction, url, self.music)
        self.interaction.response.send_message.assert_awaited_once()
        self.music.admit_request.assert_not_awaited()
        self.music.lookup_media.assert_not_awaited()
        self.music.enqueue_prepared.assert_not_awaited()

    async def test_unsafe_extracted_stream_is_not_passed_to_ffmpeg(self):
        info = dict(video(ORIGINAL, TITLE), url="http://127.0.0.1/media")
        self.music.lookup_media.return_value = info
        with patch("cogs.karaoke.run_process") as run:
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        run.assert_not_awaited()
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once()

    async def test_long_metadata_rejected_before_decoding(self):
        with patch.dict(os.environ, KARAOKE_MAX_SECONDS="120"):
            karaoke = Karaoke(self.bot)
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE, 120.1)
        with patch("cogs.karaoke.prepare_audio") as prepare:
            await karaoke._karaoke(self.interaction, TITLE, self.music)
        prepare.assert_not_awaited()
        self.assertIn("120 seconds", self.music.fail.await_args.args[1])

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
                karaoke = Karaoke(self.bot)
                self.addAsyncCleanup(karaoke.cog_unload)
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
                        asyncio.create_task(karaoke.local_instrumental(query, NS(start=AsyncMock()), self.music))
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
                self.karaoke.local_instrumental(TITLE, NS(start=AsyncMock()), self.music),
                self.karaoke.local_instrumental(TITLE, NS(start=AsyncMock()), self.music),
            )
        separate.assert_awaited_once()
        first.release()
        self.assertTrue(Path(second.audio_path).is_file())
        second.release()
        self.assertFalse(Path(second.audio_path).exists())

    async def test_cancelling_first_guild_keeps_shared_song_for_other_guild(self):
        self.karaoke.cache = InstrumentalCache(0)
        started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        second = NS(**vars(self.interaction))
        second.guild = NS(id=2, voice_client=None)

        async def separate(info, lookup, seconds):
            started.set()
            await release.wait()
            return file_for(ORIGINAL)

        def resolve(_, query):
            if query == MATCH:
                joined.set()
            return video(ORIGINAL, TITLE)

        self.music.lookup_media.side_effect = resolve
        with (patch("cogs.karaoke.prepare_audio", side_effect=separate) as prepare,
              patch("cogs.lyrics.lookup_lyrics", new=AsyncMock(return_value=Lyrics()))):
            first = asyncio.create_task(self.karaoke._karaoke(self.interaction, TITLE, self.music))
            await asyncio.wait_for(started.wait(), 1)
            other = asyncio.create_task(self.karaoke._karaoke(second, MATCH, self.music))
            await asyncio.wait_for(joined.wait(), 1)
            await self.karaoke.on_feature_toggle(self.interaction.guild, "karaoke", False)
            self.assertTrue(first.cancelled())
            release.set()
            await asyncio.wait_for(other, 1)
        self.assertEqual(prepare.await_count, 1)
        self.music.enqueue_prepared.assert_awaited_once()
        self.assertIs(self.music.enqueue_prepared.await_args.args[0], second)

    async def test_last_cancellation_reaps_work_and_discards_temporary_files(self):
        entered = asyncio.Event()
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE)

        async def blocked(args, root, stage):
            (root / "input.wav").write_bytes(b"partial")
            entered.set()
            await asyncio.Future()

        with (patch("cogs.music.MAX_QUEUE_SIZE", 1), patch("cogs.karaoke.validate_url"),
              patch("cogs.karaoke.run_process", side_effect=blocked) as run):
            task = asyncio.create_task(Karaoke.karaoke.callback(self.karaoke, self.interaction, TITLE))
            await asyncio.wait_for(entered.wait(), 1)
            state = self.music.state(self.interaction.guild)
            self.assertEqual(state.pending_requests, 1)
            self.assertEqual(state.karaoke_request, (self.interaction.user.voice.channel, task))
            await self.karaoke.on_feature_toggle(self.interaction.guild, "karaoke", False)
            self.assertTrue(task.cancelled())
            self.assertIsNone(state.karaoke_request)
            self.assertEqual(state.pending_requests, 0)
            self.assertFalse(run.await_args.args[1].parent.exists())
        self.music.enqueue_prepared.assert_not_awaited()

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
            self.karaoke.heavy_jobs = asyncio.Semaphore(0)
            await asyncio.wait_for(self.karaoke._karaoke(self.interaction, ORIGINAL, self.music), 1)
        self.music.lookup_media.assert_awaited_once_with(extract_info, TITLE)
        prepare.assert_awaited_once_with(resolved, self.music.lookup_media, self.karaoke.max_seconds)
        self.assertEqual(self.music.enqueue_prepared.await_count, 2)

    async def test_failed_separation_never_queues_original(self):
        self.music.lookup_media.return_value = video(ORIGINAL, TITLE)
        with (patch("cogs.karaoke.prepare_audio", side_effect=PreparationError(STREAM)),
              self.assertLogs("musicbot.karaoke", level="INFO") as logs):
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once_with(self.interaction, STREAM)
        output = "\n".join(logs.output)
        self.assertNotIn(STREAM, output)
        self.assertNotIn(TITLE, output)
        self.assertNotIn(ORIGINAL, output)

    async def test_blocked_source_does_not_start_separation(self):
        self.music.lookup_media.side_effect = DownloadError("Sign in")
        with patch("cogs.karaoke.prepare_audio", new=AsyncMock()) as prepare:
            await self.karaoke._karaoke(self.interaction, TITLE, self.music)
        prepare.assert_not_awaited()
        self.music.enqueue_prepared.assert_not_awaited()
        self.music.fail.assert_awaited_once()

    async def test_playlist_rejected_before_lookup(self):
        await self.karaoke._karaoke(self.interaction, "https://www.youtube.com/playlist?list=PLexample", self.music)
        self.music.admit_request.assert_not_awaited()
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
