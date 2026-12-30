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
from cogs.features import FeatureTree
from cogs.karaoke import Karaoke, PreparationError, prepare_audio
from cogs.messages import PublicMessages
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
        self.vc = NS(is_paused=lambda: False, is_playing=lambda: False, play=Mock(), channel=object())
        self.guild = NS(id=7, voice_client=self.vc)
        self.music = Music(NS(features=NS(enabled=lambda *_: True), messages=NS(reply=AsyncMock())))
        self.addCleanup(self.music.songs.close)
        self.music.panels.announce = AsyncMock()
        self.state = self.music.state(self.guild)
        self.addAsyncCleanup(self.music.clear_tracks, self.state, "test finished")

    def request(self, channel=None):
        return NS(guild=self.guild, channel=object(),
                  user=NS(id=11, display_name="me", voice=NS(channel=channel or self.vc.channel)),
                  response=NS(is_done=lambda: True))

    def autocomplete_request(self, command, request_id=1):
        self.music.bot.get_cog = lambda name: self.music
        request = self.request()
        request.id = request_id
        request.type = discord.InteractionType.autocomplete
        request.command = command
        request.client = self.music.bot
        request.guild_id = self.guild.id
        request.response.is_done = lambda: False
        request.response.autocomplete = AsyncMock()
        return request

    async def test_same_title_suggestions_queue_the_selected_recording(self):
        request = self.autocomplete_request(self.music.play)
        rows = [
            dict(title="My Way", artists=[dict(name="KATSEYE")], duration_seconds=155, videoId="AAAAAAAAAAA"),
            dict(title="My Way", artists=[dict(name="Frank Sinatra")], duration_seconds=275, videoId="BBBBBBBBBBB"),
        ]
        with patch("cogs.song_search._search", return_value=rows):
            await self.music.play._invoke_autocomplete(request, "query", NS(query="my way"))
        choices = request.response.autocomplete.await_args.args[0]
        self.assertEqual([c.name for c in choices], ["My Way - KATSEYE [02:35]", "My Way - Frank Sinatra [04:35]"])
        self.state.current = Track("playing", "playing", 42, "me")
        self.music.panels.refresh_panel = AsyncMock()
        await self.music.play.callback(self.music, self.request(), choices[1].value)
        track, = self.state.queue
        self.assertEqual(track.webpage_url, "https://www.youtube.com/watch?v=BBBBBBBBBBB")
        self.assertEqual((track.title, track.duration), ("My Way - Frank Sinatra", 275))

    async def test_karaoke_choices_skip_duplicates_and_keep_duration_on_long_titles(self):
        request = self.autocomplete_request(Karaoke.karaoke)
        row = dict(title="Extended " * 20, artists=[dict(name="Artist")], duration_seconds=3650, videoId="AAAAAAAAAAA")
        rows = [dict(row, isAvailable=False), dict(row, videoId="bad/link"), row, row]
        with patch("cogs.song_search._search", return_value=rows):
            await Karaoke.karaoke._invoke_autocomplete(request, "query", NS(query="extended"))
        choice, = request.response.autocomplete.await_args.args[0]
        self.assertLessEqual(len(choice.name), 100)
        self.assertTrue(choice.name.endswith("… - Artist [1:00:50]"))

    async def test_autocomplete_does_not_send_links_or_superseded_text_to_search(self):
        first = self.autocomplete_request(self.music.play)
        second = self.autocomplete_request(self.music.play, 2)
        with patch("cogs.song_search._search", side_effect=TimeoutError) as search:
            for query in ("", "m", "https://youtube.com/playlist?list=abc", "youtu.be/AAAAAAAAAAA"):
                self.assertEqual(await self.music.songs.choices(first, query), [])
            results = await asyncio.gather(
                self.music.songs.choices(first, "my"), self.music.songs.choices(second, "my way"),
            )
        self.assertEqual(results, [[], []])
        search.assert_called_once_with("my way")

    async def test_disabled_music_returns_empty_autocomplete_instead_of_a_message(self):
        request = self.autocomplete_request(self.music.play)
        self.music.bot.features.enabled = lambda guild, feature: feature != "music"
        allowed = await FeatureTree.interaction_check(NS(client=self.music.bot), request)
        self.assertFalse(allowed)
        request.response.autocomplete.assert_awaited_once_with([])

    async def test_skip_cancels_first_lookup_and_requires_the_same_voice_channel(self):
        self.guild.voice_client = None
        entered = asyncio.Event()

        async def slow(*args):
            entered.set()
            await asyncio.Future()

        self.music.join_voice = slow
        self.music.lookup_media = slow
        request = self.request()
        task = asyncio.create_task(self.music.enqueue(request, "search"))
        await asyncio.wait_for(entered.wait(), 1)
        await self.music.skip.callback(self.music, self.request(object()))
        self.assertFalse(self.state.loading.done())
        await self.music.skip.callback(self.music, request)
        await asyncio.wait_for(task, 1)
        self.assertIsNone(self.state.current)
        self.assertIsNone(self.state.loading)
        self.assertEqual(self.state.pending_requests, 0)
        self.vc.play.assert_not_called()

    async def test_startup_timeout_advances_past_a_stalled_lookup(self):
        self.state.queue.extend([Track(name, name, 42, "me") for name in ("slow", "next")])

        async def lookup(function, query):
            if query == "slow":
                await asyncio.Future()
            return dict(youtube(), title=query)

        self.music.lookup_media = lookup
        with patch("cogs.player.STARTUP_SECONDS", 0.1), patch("cogs.audio.discord.FFmpegOpusAudio", return_value=packets(b"ok")):
            await asyncio.wait_for(self.music.play_next(self.guild), 1)
        self.assertEqual(self.state.current.title, "next")
        self.assertIn("slow", self.music.panels.announce.await_args.args[1])
        self.vc.play.assert_called_once()

    async def test_skip_during_open_moves_to_next_track(self):
        entered = asyncio.Event()

        async def lookup(function, query):
            if query == "slow":
                entered.set()
                await asyncio.Future()
            return dict(youtube(), title=query)

        self.music.lookup_media = lookup
        self.state.queue.extend([Track(name, name, 42, "me") for name in ("slow", "next")])
        with patch("cogs.audio.discord.FFmpegOpusAudio", return_value=packets(b"ok")):
            task = asyncio.create_task(self.music.play_next(self.guild))
            await asyncio.wait_for(entered.wait(), 1)
            await self.music.skip.callback(self.music, self.request())
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.state.current.title, "next")
        self.vc.play.assert_called_once()

    async def test_early_eof_resumes_once_with_clock_and_first_packet_intact(self):
        self.state.queue.append(Track("song", "query", 42, "me"))
        self.music.lookup_media = AsyncMock(return_value=youtube())
        with patch("cogs.audio.discord.FFmpegOpusAudio", side_effect=[packets(b"a"), packets(b"b")]) as start:
            await self.music.play_next(self.guild)
            track = self.state.current
            track.lyrics.frames = 1050
            await self.music.play_next(self.guild, completed=track, ended=True)
            self.assertEqual(self.music.lookup_media.await_args.args[1], youtube()["webpage_url"])
            self.assertIn("-ss 21.0", start.call_args.kwargs["before_options"])
            self.assertEqual(self.vc.play.call_args.args[0].read(), b"b")
            self.assertEqual(track.lyrics.frames, 1051)
            self.state.loop = True
            await self.music.play_next(self.guild, completed=track, ended=True)
        self.assertIsNone(self.state.current)
        self.assertFalse(self.state.loop)
        self.assertEqual(start.call_count, 2)

    async def test_intentional_skip_does_not_resume(self):
        self.state.queue.append(Track("song", "query", 42, "me"))
        self.music.lookup_media = AsyncMock(return_value=youtube())
        with patch("cogs.audio.discord.FFmpegOpusAudio", return_value=packets(b"a")):
            await self.music.play_next(self.guild)
            self.vc.is_playing = lambda: True
            self.vc.stop = Mock()
            await self.music.skip.callback(self.music, self.request())
            self.vc.stop.assert_called_once()
            await self.music.play_next(self.guild, completed=self.state.current, ended=True, failed=True)
        self.assertIsNone(self.state.current)
        self.music.lookup_media.assert_awaited_once()

    async def test_queue_limit_rejects_whole_playlist_and_rechecks_after_preparation(self):
        request = self.request()
        self.state.current = Track("playing", "playing", 42, "me")
        self.state.queue.append(Track("waiting", "waiting", 42, "me"))
        self.music.bot.messages.edit = AsyncMock()
        with patch("cogs.music.MAX_QUEUE_SIZE", 2):
            await self.music.enqueue_playlist(request, "list", [{"url": "one"}, {"url": "two"}], started=None)
            self.assertEqual([t.title for t in self.state.queue], ["waiting"])
            self.assertTrue(self.music.bot.messages.reply.await_args.kwargs["ephemeral"])
            self.state.queue.append(Track("another", "another", 42, "me"))
            self.assertFalse(await self.music.admit_request(request))
            prepared = Track("ready", "ready", 42, "me", karaoke=NS(enqueued=False))
            self.assertFalse(await self.music.add_tracks(request, [prepared], object()))
            self.assertFalse(prepared.karaoke.enqueued)
            self.assertNotIn(prepared, self.state.queue)

    async def test_request_cooldown_is_per_member_and_server(self):
        request = self.request()
        with patch("cogs.music.REQUEST_COOLDOWN", 3):
            self.assertTrue(await self.music.admit_request(request))
            self.assertFalse(await self.music.admit_request(request))
            request.guild = NS(id=8)
            self.assertTrue(await self.music.admit_request(request))
            request.user.id = 12
            self.assertTrue(await self.music.admit_request(request))

    async def test_maintenance_expires_idle_hooks_and_preserves_active_work(self):
        bot = self.music.bot
        bot.messages = PublicMessages(bot)
        bot.messages.webhooks.update({1: (0, object()), 2: (2300, object())})
        bot.voice_clients = []
        bot.get_guild = lambda _: None
        self.music.state(NS(id=8)).pending_requests = 1
        with patch("cogs.messages.monotonic", return_value=2400):
            await self.music.maintenance()
        self.assertEqual(list(bot.messages.webhooks), [2])
        self.assertEqual(list(self.music.states), [8])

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
        self.music.lookup_media = AsyncMock(side_effect=[denied, denied, denied, dict(youtube(), title="next")])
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
