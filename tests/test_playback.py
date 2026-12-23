import asyncio
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from cogs.audio import open_stream
from cogs.karaoke import PreparationError, prepare_audio
from cogs.music import Music
from cogs.player import Track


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


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vc = NS(is_paused=lambda: False, is_playing=lambda: False, play=Mock(), channel=object())
        self.guild = NS(id=7, voice_client=self.vc)
        self.music = Music(NS(features=NS(enabled=lambda *_: True), messages=NS(reply=AsyncMock())))
        self.music.panels.announce = AsyncMock()
        self.state = self.music.state(self.guild)
        self.addAsyncCleanup(self.music.clear_tracks, self.state, "test finished")

    async def test_waiting_search_is_resolved_on_advance_and_first_packet_is_not_lost(self):
        current = self.state.current = Track("first", "first", 60, "me")
        self.vc.is_playing = lambda: True
        self.music.lookup_media = AsyncMock(return_value=youtube())
        user = NS(display_name="me", voice=NS(channel=self.vc.channel))
        request = NS(user=user, guild=self.guild, channel=object())
        await self.music._enqueue_query(request, "find this song")
        self.music.lookup_media.assert_not_awaited()
        self.assertEqual(len(self.state.queue), 1)
        self.vc.is_playing = lambda: False
        bad, good = packets(), packets(b"first packet", b"second packet")
        with patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[bad, good]) as start:
            await self.music.play_next(self.guild, completed=current)
        self.music.lookup_media.assert_awaited_once()
        self.assertEqual([c.args[0] for c in start.call_args_list],
                         ["https://example.test/audio", "https://example.test/backup"])
        bad.cleanup.assert_called_once()
        self.assertEqual(self.state.current.title, "Song")
        self.assertEqual(self.state.current.lyrics.frames, 0)
        source = self.vc.play.call_args.args[0]
        self.assertEqual([source.read(), source.read()], [b"first packet", b"second packet"])
        self.assertEqual(self.state.current.lyrics.frames, 2)
        good.cleanup.assert_not_called()

    async def test_all_formats_denied_reports_failure_and_advances(self):
        self.state.queue.extend([Track(name, name, 42, "me") for name in ("denied", "next")])
        denied = dict(youtube(), title="denied")
        self.music.lookup_media = AsyncMock(side_effect=[denied, denied, dict(youtube(), title="next")])
        with patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[packets(), packets(), packets(b"ok")]):
            await self.music.play_next(self.guild)
        self.assertEqual(self.state.current.title, "next")
        self.assertIn("denied", self.music.panels.announce.await_args.args[1])
        self.vc.play.assert_called_once()
        self.assertEqual(self.vc.play.call_args.args[0].read(), b"ok")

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
