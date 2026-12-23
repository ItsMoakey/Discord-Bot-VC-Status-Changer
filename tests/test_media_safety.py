import socket
import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.response import addinfourl

from yt_dlp.networking.exceptions import RequestError

from cogs.media_safety import SafeYoutubeDL, validate_query, validate_url


def answers(*addresses):
    return [(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443))
            for host in addresses]


class MediaSafetyTests(unittest.TestCase):
    @patch("socket.getaddrinfo", side_effect=AssertionError("query validation must not do DNS"))
    def test_search_and_public_links_need_no_dns_at_submission(self, _):
        for query in (
            "AC/DC - Back In Black", "今夜の歌", "1999", "https://youtu.be/AAAAAAAAAAA",
            "https://www.youtube.com/watch?v=AAAAAAAAAAA&list=PLexample",
            "https://www.youtube.com/playlist?list=PLexample",
            "https://soundcloud.com/artist/sets/album", "http://cdn.example.org:8000/live%20audio",
            "https://[2606:4700:4700::1111]/song", "https://1.1.1.1/song",
        ):
            with self.subTest(query=query):
                validate_query(query)

    def test_rejects_non_public_or_ambiguous_input(self):
        for query in (
            "", "file:///etc/passwd", "ytsearch:track", "data:audio/ogg;base64,YQ==",
            "//example.org/audio", "https:example.org", "https://user:pass@example.org",
            "https://@example.org", "http://example.org:99999/", "https://example.org:0",
            "https://example.org\\@other.org", "http://example.org\n.evil.org",
            "http://localhost./", "http://test.localhost/", "https://router.lan/",
            "http://printer.local/", "http://metadata.google.internal/", "http://server/",
            "127.0.0.1", "http://127.1/", "http://2130706433/", "http://0x7f000001/",
            "http://0177.0.0.1/", "http://%31%32%37.0.0.1/", "http://100.64.0.1/",
            "http://169.254.169.254/", "http://192.0.0.8/", "http://224.0.0.1/", "http://[::1]/",
            "http://[::ffff:10.0.0.1]/", "http://[fe80::1%25eth0]/", "http://[fc00::1]/",
            "http://[64:ff9b::7f00:1]/", "http://[2002:7f00:1::]/",
        ):
            with self.subTest(query=query), self.assertRaises(ValueError):
                validate_query(query)

    def test_all_dns_answers_must_be_public(self):
        url = "https://cdn.example.org/music"
        with patch("socket.getaddrinfo", return_value=answers("1.1.1.1", "2606:4700:4700::1111")):
            validate_url(url)
        for result in ([], answers("1.1.1.1", "::1"), answers("192.168.1.2", "1.1.1.1")):
            with self.subTest(result=result), patch("socket.getaddrinfo", return_value=result):
                with self.assertRaises(ValueError):
                    validate_url(url)
        with patch("socket.getaddrinfo", side_effect=socket.gaierror), self.assertRaises(ValueError):
            validate_url(url)

    @patch("socket.socket.connect", side_effect=AssertionError("no live connections"))
    def test_downloader_blocks_private_redirect_before_opening_it(self, _):
        url = "https://cdn.example.org/audio"
        headers = Message()
        headers["Location"] = "//other.example.org/segment"
        redirect = addinfourl(BytesIO(), headers, url, 302)
        redirect.msg = "Found"
        with (
            SafeYoutubeDL({"quiet": True, "proxy": ""}, auto_init=False) as ydl,
            patch("socket.getaddrinfo", side_effect=[answers("1.1.1.1"), answers("10.0.0.1")]) as resolve,
            patch("yt_dlp.networking._urllib.HTTPHandler.do_open", return_value=redirect) as send,
        ):
            with self.assertRaises(RequestError):
                ydl.urlopen(url)
            self.assertEqual([call.args[0] for call in resolve.call_args_list], ["cdn.example.org", "other.example.org"])
            send.assert_called_once()

    def test_extractor_requests_cannot_supply_credentials_or_local_urls(self):
        with (
            SafeYoutubeDL({"quiet": True, "proxy": ""}, auto_init=False) as ydl,
            patch("socket.getaddrinfo", side_effect=AssertionError("no DNS for invalid requests")),
            patch("yt_dlp.networking._urllib.HTTPHandler.do_open") as send,
        ):
            for url in ("https://user:pass@cdn.example.org/", "http://127.0.0.1/song"):
                with self.subTest(url=url), self.assertRaises(RequestError):
                    ydl.urlopen(url)
            send.assert_not_called()
