"""Check public media destinations before lookup and on each yt-dlp request."""

import re
import socket
from ipaddress import IPv6Address, ip_address, ip_network
from urllib.parse import urlsplit
from urllib.request import BaseHandler, Request

from yt_dlp import YoutubeDL
from yt_dlp.networking._urllib import UrllibRH
from yt_dlp.networking.exceptions import RequestError

# FFmpeg follows redirects and playlist segments itself. Network policy must
# also restrict its destinations, including after a DNS change.
FFMPEG_INPUT_OPTIONS = ("-protocol_whitelist", "http,https,tcp,tls,crypto")

_INVALID = "Choose a public HTTP or HTTPS media link without credentials."
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})\.?")
_NUMERIC_HOST = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}")
_LOCAL = (".localhost", ".local", ".localdomain", ".lan", ".internal", ".intranet", ".home", ".home.arpa", ".onion")
_GLOBAL_V6 = ip_network("2000::/3")
_PROTOCOL_ASSIGNMENTS = ip_network("192.0.0.0/24")


def _check_address(host: str) -> None:
    try:
        address = ip_address(host)
    except ValueError:
        raise ValueError(_INVALID) from None
    if isinstance(address, IPv6Address):
        # Check embedded IPv4 directly. Don't accept transition tunnels or NAT64.
        if mapped := address.ipv4_mapped:
            address = mapped
        elif address not in _GLOBAL_V6 or address.sixtofour or address.teredo:
            raise ValueError(_INVALID)
    # Python 3.11 and 3.12 still classify parts of 192.0.0.0/24 as global.
    if not address.is_global or address.is_multicast or address in _PROTOCOL_ASSIGNMENTS:
        raise ValueError(_INVALID)


def _destination(url: str) -> tuple[str, int] | None:
    """Return a DNS lookup only for a valid, non-literal HTTP(S) authority."""
    if re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise ValueError(_INVALID)
    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    if parts.scheme not in ("http", "https") or not host or port == 0 or "%" in host:
        raise ValueError(_INVALID)

    # Reject userinfo, ambiguous bracket/port syntax and escaped hostnames.
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    if parts.netloc.lower() != authority or not parts.netloc.isascii():
        raise ValueError(_INVALID)

    if _DOMAIN.fullmatch(host):
        if len(host.rstrip(".")) > 253 or ("." + host.rstrip(".")).endswith(_LOCAL):
            raise ValueError(_INVALID)
        return host, port or (443 if parts.scheme == "https" else 80)

    # ip_address, unlike some OS resolvers, rejects octal, hex and short IPv4.
    _check_address(host)
    return None


def validate_query(query: str) -> None:
    """Validate a search or link without doing DNS on the event loop."""
    query = query.strip()
    if not query or query.startswith(("/", "./", "../")) or re.search(r"[\x00-\x1f\x7f\\]", query):
        raise ValueError(_INVALID)
    if _SCHEME.match(query) or "://" in query:
        _destination(query)
    elif not re.search(r"\s", query):
        # Keep numeric song titles like "1999" as searches. Some extractors
        # recognize host/path links even when the scheme is omitted.
        if query.isdecimal() and len(query) <= 4:
            return
        host = re.split(r"[/?#]", query, maxsplit=1)[0].lower().rstrip(".")
        if ("." + host).endswith(_LOCAL) or ":" in host or "@" in host or _NUMERIC_HOST.fullmatch(host):
            _destination("https://" + query)


def validate_url(url: str) -> None:
    """Blocking: require every resolved address to be public, not just the first."""
    destination = _destination(url)
    if destination is None:
        return
    try:
        addresses = socket.getaddrinfo(*destination, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Couldn't resolve the media host.") from exc
    if not addresses:
        raise ValueError(_INVALID)
    for _, _, _, _, sockaddr in addresses:
        _check_address(sockaddr[0])


class _PublicDestination(BaseHandler):
    def default_open(self, req):
        # urllib re-enters the opener for each redirect, before protocol dispatch.
        validate_url(req.full_url)


class _PublicUrllibRH(UrllibRH):
    RH_KEY = "Urllib"

    def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
        # A proxy could resolve the destination differently or be local itself.
        opener = super()._create_instance({}, cookiejar, legacy_ssl_support)
        opener.add_handler(_PublicDestination())
        return opener


class SafeYoutubeDL(YoutubeDL):
    """Use only the guarded transport, never an unchecked fallback handler."""

    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([_PublicUrllibRH])

    def urlopen(self, req):
        # yt-dlp otherwise turns embedded credentials into an Authorization header.
        url = req.get_full_url() if isinstance(req, Request) else getattr(req, "url", req)
        if "@" in url and "@" in urlsplit(url).netloc:
            raise RequestError(_INVALID)
        return super().urlopen(req)
