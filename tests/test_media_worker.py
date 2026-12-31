import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from yt_dlp.utils import DownloadError

from cogs import audio, media_worker as worker


class MediaRecoveryTests(unittest.IsolatedAsyncioTestCase):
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
