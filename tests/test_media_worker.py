import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from yt_dlp.utils import DownloadError

from cogs import audio, media_worker as worker, song_search


class SearchCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.songs = song_search.SongSearch()
        self.addCleanup(self.songs.close)
        self.rows = [dict(title="Song", artists=[dict(name="Artist")], duration_seconds=90, videoId="AAAAAAAAAAA")]

    async def choices(self, number, query):
        request = SimpleNamespace(id=number, user=SimpleNamespace(id=7))
        return await self.songs.choices(request, query)

    async def test_hit_skips_debounce_and_supersedes_an_older_request(self):
        with (patch.object(song_search, "_search", return_value=self.rows) as search,
              patch.object(asyncio, "sleep", new_callable=AsyncMock) as debounce):
            first, = await self.choices(1, "Song")
            entered = asyncio.Event()
            release = asyncio.Event()

            async def pause(_):
                entered.set()
                await release.wait()

            debounce.side_effect = pause
            older = asyncio.create_task(self.choices(2, "different"))
            await entered.wait()
            release.set()
            cached, = await self.choices(3, " song ")
            self.assertEqual(await older, [])
            self.assertEqual(cached.value, first.value)
            self.assertEqual(self.songs.recent[cached.value], ("Song - Artist", 90))
            self.assertEqual(debounce.await_count, 2)
            search.assert_called_once_with("Song")

    async def test_expiry_and_capacity_force_new_searches(self):
        with (patch.object(song_search, "_search", return_value=self.rows) as search,
              patch.object(song_search, "monotonic", return_value=0) as clock,
              patch.object(song_search, "CACHE_LIMIT", 2),
              patch.object(asyncio, "sleep", new_callable=AsyncMock)):
            for number, query in enumerate(("one", "two", "one", "three", "two")):
                await self.choices(number, query)
            clock.return_value = song_search.CACHE_SECONDS
            await self.choices(5, "two")
            self.assertEqual(search.call_args_list, [call(q) for q in ("one", "two", "three", "two", "two")])


class MediaRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_and_first_packet_times_are_separate(self):
        timings = {"provider_ms": 0, "ffmpeg_ms": 0}
        source = Mock()
        source.read.return_value = b"packet"
        with (patch.object(audio, "extract_info", return_value={"url": "https://example.org/?signature=secret"}),
              patch.object(audio, "validate_url"),
              patch.object(audio.discord, "FFmpegOpusAudio", return_value=source),
              patch.object(audio, "perf_counter_ns", side_effect=[0, 12_000_000, 15_000_000, 22_000_000])):
            await worker._open("song", 0, timings)
        self.assertEqual(timings, {"provider_ms": 12, "ffmpeg_ms": 7})

    async def test_temporary_failure_retries_same_recording_and_offset(self):
        url = "https://example.org/recording"
        info = {"webpage_url": url}
        with (patch.object(audio, "extract_info", side_effect=[DownloadError("HTTP Error 503"), info]) as extract,
              patch.object(audio, "open_stream", return_value=(None, b"audio")) as start,
              patch.object(asyncio, "sleep", new_callable=AsyncMock)):
            result, _, packet = await worker._open(url, 27)
        self.assertEqual(extract.call_args_list, [call(url), call(url)])
        self.assertEqual(start.await_args.kwargs["offset"], 27)
        self.assertEqual((result, packet), (info, b"audio"))

    async def test_timeout_retry_is_bounded_and_cancellable(self):
        lookup = AsyncMock(side_effect=TimeoutError())
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(TimeoutError):
                await worker._lookup(lookup, audio.extract_playlist, "playlist")
        self.assertEqual(lookup.await_count, 2)
        lookup.reset_mock()
        with patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                await worker._lookup(lookup, audio.extract_playlist, "playlist")
        self.assertEqual(lookup.await_count, 1)

    async def test_refusals_never_retry_or_disclose_source_details(self):
        for reason, expected in (("HTTP Error 403", "403"), ("HTTP Error 429", "rate limiting"),
                                 ("Sign in to confirm", "sign-in"), ("Private video", "unavailable")):
            with self.subTest(reason=reason):
                error = DownloadError(f"{reason}: https://example.org/?signature=secret")
                lookup = AsyncMock(side_effect=error)
                with self.assertRaises(DownloadError):
                    await worker._lookup(lookup, audio.extract_info, "song")
                self.assertEqual(lookup.await_count, 1)
                self.assertIn(expected, worker.failure(error))
                self.assertNotIn("secret", worker.failure(error))

    async def test_anonymous_refresh_stops_on_challenge(self):
        url = "https://example.org/recording"
        info = {"extractor_key": "Youtube", "url": "https://example.org/audio", "webpage_url": url}
        source = Mock()
        source.read.return_value = b""
        with (patch.object(audio, "YOUTUBE_COOKIE_FILE", None), patch.object(audio, "validate_url"),
              patch.object(audio.discord, "FFmpegOpusAudio", return_value=source),
              patch.object(audio, "extract_info", side_effect=[info, DownloadError("Sign in to confirm")]) as extract):
            with self.assertRaisesRegex(worker.MediaError, "sign-in"):
                await worker._open(url, 0)
        self.assertEqual(extract.call_count, 2)
        source.cleanup.assert_called_once()

    async def test_exhausted_stream_reports_only_http_status(self):
        def denied(url, *, stderr, **kwargs):
            stderr.write(f"HTTP error 403 Forbidden: {url}".encode())
            source = Mock()
            source.read.return_value = b""
            return source

        with (patch.object(audio, "validate_url"), patch.object(audio.discord, "FFmpegOpusAudio", side_effect=denied)):
            with self.assertRaises(audio.StreamUnavailable) as caught:
                await audio.open_stream({"url": "https://example.org/?signature=secret"}, AsyncMock())
        message = worker.failure(caught.exception)
        self.assertIn("403", message)
        self.assertNotIn("secret", message)
