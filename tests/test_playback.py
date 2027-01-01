import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord
from yt_dlp.utils import DownloadError, ExtractorError

from cogs.audio import extract_info, open_stream, stream_input_options
from cogs.karaoke import PreparationError, prepare_audio


def youtube():
    return {
        "extractor_key": "Youtube", "title": "Song", "duration": 42,
        "webpage_url": "https://www.youtube.com/watch?v=AAAAAAAAAAA",
        "url": "https://example.test/audio",
        "formats": [
            {"url": "https://example.test/backup", "protocol": "https", "acodec": "aac"},
            {"url": "https://example.test/segments", "protocol": "m3u8_native", "acodec": "aac"},
            {"url": "https://example.test/video", "protocol": "https", "acodec": "none"},
            {"url": "https://example.test/audio", "protocol": "https", "acodec": "opus"},
        ],
    }


def packets(*data):
    source = Mock()
    source.read.side_effect = [b"OpusHead", b"OpusTags", *data, b""]
    return source


class SessionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "cookies.txt"
        self.enterContext(patch("cogs.audio.YOUTUBE_COOKIE_FILE", str(self.path)))
        self.enterContext(patch("cogs.audio.validate_url"))
        self.export = (
            "# Netscape HTTP Cookie File\n"
            ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\ttest\n"
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\ttest\n"
            ".example.org\tTRUE\t/\tTRUE\t0\tother\tunrelated\n"
        )
        self.path.write_text(self.export)
        self.video = dict(youtube(), id="AAAAAAAAAAA", availability="public", extractor_key="Youtube")
        cause = ExtractorError("Sign in to confirm you’re not a bot", video_id=self.video["id"], ie="youtube")
        self.challenge = DownloadError(str(cause), (type(cause), cause, None))

    def test_blocked_search_retries_only_selected_video_and_does_not_persist_cookies(self):
        def resolve(ydl, url, **kwargs):
            if url == "search terms":
                self.assertFalse(list(ydl.cookiejar))
                raise self.challenge
            self.assertEqual(url, self.video["webpage_url"])
            self.assertEqual({cookie.domain for cookie in ydl.cookiejar}, {".youtube.com"})
            return self.video

        with patch("cogs.audio.SafeYoutubeDL.extract_info", autospec=True, side_effect=resolve):
            self.assertEqual(extract_info("search terms")["id"], self.video["id"])
        self.assertEqual(self.path.read_text(), self.export)
        options = stream_input_options({"http_headers": {
            "COOKIE": "session", "Authorization": "secret", "User-Agent": "test",
        }})
        self.assertEqual(options[-1], "User-Agent: test\r\n")

    def test_restricted_or_different_video_never_reaches_shared_playback(self):
        for change in ({"availability": "private"}, {"availability": None}, {"age_limit": 18}, {"id": "BBBBBBBBBBB"}):
            with (self.subTest(change=change), patch("cogs.audio.SafeYoutubeDL.extract_info",
                  side_effect=[self.challenge, dict(self.video, **change)]), self.assertRaises(DownloadError)):
                extract_info(self.video["webpage_url"])

    def test_other_sites_and_unusable_session_do_not_send_credentials(self):
        for url in ("https://example.org/video", self.video["webpage_url"]):
            if url == self.video["webpage_url"]:
                self.path.write_text(self.export.replace("LOGIN_INFO", "EXPIRED"))
            with (self.subTest(url=url), patch("cogs.audio.SafeYoutubeDL.extract_info",
                  side_effect=self.challenge) as resolve, self.assertRaises(DownloadError)):
                extract_info(url)
            resolve.assert_called_once()


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("cogs.audio.validate_url"))
        self.enterContext(patch("cogs.karaoke.validate_url"))

    async def test_denied_single_format_refreshes_only_the_same_song(self):
        original = dict(youtube(), formats=[])
        refresh = AsyncMock(return_value=dict(original, url="https://example.test/fresh"))
        with patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[packets(), packets(b"ok")]) as start:
            source, packet = await open_stream(original, refresh)
        refresh.assert_awaited_once()
        self.assertEqual(refresh.await_args.args[1], original["webpage_url"])
        self.assertEqual(start.call_args.args[0], "https://example.test/fresh")
        self.assertEqual(packet, b"ok")
        source.cleanup()

    async def test_denied_format_uses_other_client_url_without_logging_signed_link(self):
        original = youtube()
        original["format_id"] = "251"
        original["formats"][0]["format_id"] = "251"
        original["url"] += "?signature=secret"
        original["formats"][-1]["url"] = original["url"]

        def start(url, *, stderr, **kwargs):
            if url == original["url"]:
                stderr.write(f"Error opening input: Server returned 403 Forbidden\n{url}".encode())
                return packets()
            self.assertEqual(url, "https://example.test/backup")
            return packets(b"audio")

        with (patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=start),
              self.assertLogs("musicbot.audio", level="WARNING") as logs):
            source, packet = await open_stream(original, AsyncMock())
        self.assertEqual(packet, b"audio")
        source.cleanup()
        self.assertIn("HTTP 403", logs.output[0])
        self.assertNotIn("secret", str(logs.output))

    async def test_failed_audio_refresh_still_retries_original_video(self):
        original = dict(youtube(), formats=[])
        fresh = dict(original, url="https://example.test/fresh")
        refresh = AsyncMock(side_effect=[DownloadError("unavailable"), fresh])
        with patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[packets(), packets(b"ok")]) as start:
            source, packet = await open_stream(original, refresh, offset=12)
        self.assertEqual([call.args[1] for call in refresh.await_args_list], [original["webpage_url"]] * 2)
        self.assertEqual(start.call_args.args[0], fresh["url"])
        self.assertIn("-ss 12", start.call_args.kwargs["before_options"])
        self.assertEqual(packet, b"ok")
        source.cleanup()

    async def test_anonymous_challenge_can_be_skipped_before_final_refresh(self):
        original = dict(youtube(), formats=[], id="AAAAAAAAAAA")
        refresh = AsyncMock(side_effect=DownloadError("Sign in to confirm you’re not a bot"))
        waiting = asyncio.Event()

        async def pause(seconds):
            waiting.set()
            await asyncio.Future()

        with (patch("cogs.audio.YOUTUBE_COOKIE_FILE", None),
              patch("cogs.audio.discord.FFmpegOpusAudio", return_value=packets()),
              patch("cogs.audio.asyncio.sleep", side_effect=pause)):
            task = asyncio.create_task(open_stream(original, refresh))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        refresh.assert_awaited_once()

    async def test_session_recovers_after_denied_stream_and_blocked_refresh(self):
        original = dict(youtube(), formats=[], id="AAAAAAAAAAA")
        fresh = dict(original, url="https://example.test/recovered", availability="public")
        with (patch("cogs.audio.YOUTUBE_COOKIE_FILE", "configured"),
              patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[packets(), packets(b"ok")]),
              patch("cogs.audio.extract_info", side_effect=DownloadError("blocked")),
              patch("cogs.audio._signed_in_video", return_value=fresh) as retry):
            source, packet = await open_stream(original, asyncio.to_thread)
        retry.assert_called_once_with(original["id"])
        self.assertEqual(packet, b"ok")
        source.cleanup()

    async def test_stalled_source_is_closed_before_retry(self):
        closed = threading.Event()
        stalled = NS(read=lambda: closed.wait(2) and b"", cleanup=closed.set)
        with (patch("cogs.audio.START_TIMEOUT", 0.1),
              patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[stalled, packets(b"ok")])):
            source, packet = await open_stream(youtube(), AsyncMock())
        self.assertTrue(closed.is_set())
        self.assertEqual(packet, b"ok")
        source.cleanup()

    async def test_karaoke_never_separates_a_denied_input(self):
        from cogs.karaoke import DecodeError
        with patch("cogs.karaoke.run_process", side_effect=DecodeError("403")) as run:
            with self.assertRaises(PreparationError):
                await prepare_audio(youtube(), AsyncMock(return_value=youtube()))
        self.assertEqual([call.args[2] for call in run.await_args_list], ["decode", "decode"])
