"""
Avatar caching (memory + disk) and async prefetch for speaker photos.

Provides a two-tier cache (``AVATAR_CACHE`` in-memory dict + on-disk files under
``settings.AVATAR_CACHE_DIR``) and an async prefetch routine that warms the cache before image
generation begins.
"""

# ruff: noqa: BLE001
import asyncio
import hashlib
import ipaddress
import socket
import warnings
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx2
from django.conf import settings
from PIL import Image

from talks.management.commands._pretalx.pretalx_models import State


if TYPE_CHECKING:
    from collections.abc import Sequence

    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.pretalx_models import Submission


# ---------------------------------------------------------------------------
# In-memory avatar cache
# ---------------------------------------------------------------------------

#: Module-level in-memory cache mapping avatar URL -> raw image bytes.
AVATAR_CACHE: dict[str, bytes] = {}

#: Hard cap on a downloaded avatar body. Speaker avatar URLs come from (semi-trusted) Pretalx
#: profile uploads, so the download is streamed and aborted past this size to bound memory: a
#: huge body (or a non-image blob) can never be fully buffered, and with the async prefetch
#: running several at once this keeps the worst case bounded.
_MAX_AVATAR_BYTES = 10 * 1024 * 1024  # 10 MiB

#: Longest time for one photo, redirects included. The timeout of httpx2 covers a single read, so a
#: server that sends a byte every few seconds could keep the import, and its lock, going for hours.
_MAX_DOWNLOAD_SECONDS = 60

#: The formats a photo may have. Pillow reads many more, and starts Ghostscript for some of them.
PHOTO_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "AVIF")


# ---------------------------------------------------------------------------
# Cache path helpers
# ---------------------------------------------------------------------------


def _url_to_cache_path(cache_dir: Path, url: str, ext: str = "webp") -> Path:
    """Return on-disk cache path for *url*, hashed with SHA-256 to avoid filename issues."""
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return cache_dir / f"{h}.{ext}"


def get_avatar_cache_dir() -> Path:
    """
    Return the private folder for the unchanged downloads.

    Never below ``MEDIA_ROOT``: the web server hands out everything there, and a photo straight from
    a phone can hold the place where it was taken.
    """
    return Path(settings.AVATAR_CACHE_DIR)


# ---------------------------------------------------------------------------
# Read / write helpers
# ---------------------------------------------------------------------------


def _is_image(data: bytes) -> bool:
    """Return True if Pillow recognizes *data* as an image in one of the ``PHOTO_FORMATS``."""
    try:
        with Image.open(BytesIO(data), formats=PHOTO_FORMATS) as image:
            image.verify()
    except Exception:
        # Pillow raises many unrelated types for bad input, SyntaxError among them.
        return False
    return True


def get_cached_avatar_bytes(cache_dir: Path, url: str) -> bytes | None:
    """
    Look up *url* in the memory cache, then disk.

    Hydrate memory on disk hit. A file that is not an image counts as a miss, so an error page that
    an earlier version stored under the avatar's name is downloaded again.
    """
    data = AVATAR_CACHE.get(url)
    if data is not None:
        return data

    path = _url_to_cache_path(cache_dir, url)
    if path.exists():
        try:
            data = path.read_bytes()
        except Exception as exc:
            warnings.warn(f"Failed to read avatar from disk cache: {exc!s}", stacklevel=2)
        else:
            if _is_image(data):
                AVATAR_CACHE[url] = data
                return data
    return None


def save_avatar_bytes(cache_dir: Path, url: str, data: bytes) -> None:
    """
    Write *data* to disk and memory cache, unless it is not an image.

    A server can answer 200 with an error or login page. The cache never expires, so storing that
    page would leave the speaker without a photo on every later card.

    Warns but does not raise on I/O errors.
    """
    if not _is_image(data):
        return
    path = _url_to_cache_path(cache_dir, url)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)
    except Exception as exc:
        warnings.warn(f"Avatar cache write failed: {exc!s}", stacklevel=2)
    AVATAR_CACHE[url] = data


def forget_avatar(url: str) -> None:
    """
    Drop the unchanged download of *url* from both caches.

    For a photo that was replaced or taken off Pretalx, and for a deleted speaker. Warns but does
    not raise on I/O errors: a file that cannot be deleted must not keep the speaker.
    """
    if not url:
        return
    AVATAR_CACHE.pop(url, None)
    try:
        _url_to_cache_path(get_avatar_cache_dir(), url).unlink(missing_ok=True)
    except OSError as exc:
        warnings.warn(f"Avatar cache delete failed: {exc!s}", stacklevel=2)


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------


_DISALLOWED_HOST_SUFFIXES = (".localhost", ".local", ".internal")
# Pretalx and Gravatar may answer an avatar URL with a redirect to a CDN. Each hop is checked like
# the first URL, so a redirect cannot lead the importer to an internal address.
_MAX_REDIRECTS = 3


def _checked_hostname(url: str) -> str | None:
    """Return the lowercased host of an HTTP(S) *url*, or None when the URL alone rules it out."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(_DISALLOWED_HOST_SUFFIXES):
        return None
    return hostname


# The NAT64 prefix (RFC 6052) carries an IPv4 address in its last 32 bits, and a NAT64 gateway
# connects to that address. Python counts the whole prefix as global, so 64:ff9b::127.0.0.1 would
# pass. The embedded address is what has to be public.
_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if a connection to *address* goes to the public internet."""
    # Python counts most multicast ranges as global, but no avatar is served from one.
    if address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address in _NAT64_PREFIX:
        return _is_public(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return address.is_global


def _all_global(infos: list[tuple[Any, ...]]) -> bool:
    """Return False if ``getaddrinfo`` found nothing, or any result is a non-public address."""
    if not infos:
        return False
    try:
        return all(_is_public(ipaddress.ip_address(info[4][0])) for info in infos)
    except ValueError:
        return False


async def _public_addresses(url: str) -> list[str]:
    """
    Return the addresses of *url*'s host, or nothing when the URL must not be requested.

    Refuses non-HTTP schemes and hosts with a loopback, link-local (cloud metadata), private, or
    reserved address before any outbound request is made. An IP literal needs no DNS, because
    ``getaddrinfo`` returns it as is. A host that does not resolve is refused, since there is
    nothing to check and the download could not work anyway.

    Resolves through the event loop, so concurrent downloads do not wait on each other's lookups.
    """
    hostname = _checked_hostname(url)
    if hostname is None:
        return []
    try:
        # The name in the form httpx2 puts on the wire. Python encodes some letters differently, so
        # a lookup of the plain name could ask for another host than the one in the request.
        name = httpx2.URL(url).raw_host.decode("ascii")
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except OSError, UnicodeError, httpx2.InvalidURL:
        # UnicodeError: a host name that cannot be encoded for DNS, such as one with an empty label.
        return []
    if not _all_global(infos):
        return []
    # Without repeats, in the order the system prefers.
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _pinned_request(url: str, address: str) -> dict[str, Any]:
    """
    Return the arguments of a request for *url* that connects to *address*.

    httpx2 would look the name up again when it connects, and a second answer could be an internal
    address (DNS rebinding). The server still gets the real name, and its certificate is checked
    against that name.
    """
    parts = httpx2.URL(url)
    return {
        "url": parts.copy_with(host=address),
        "headers": {"Host": parts.netloc.decode("ascii")},
        "extensions": {"sni_hostname": parts.raw_host.decode("ascii")},
    }


def _redirect_target(url: str, response: httpx2.Response) -> str:
    """Return the absolute URL that the *response* to a request for *url* points to."""
    # Not joined with response.url: that one holds the address in place of the name.
    return str(httpx2.URL(url).join(response.headers["location"]))


def _declared_too_large(response: httpx2.Response) -> bool:
    """Return True if the response advertises a Content-Length over the cap (cheap early reject)."""
    content_length = response.headers.get("content-length")
    if content_length is None or not content_length.isdigit():
        return False
    return int(content_length) > _MAX_AVATAR_BYTES


async def _read_capped(response: httpx2.Response) -> bytes | None:
    """Read the body of a successful *response*, or return None once it passes the size cap."""
    response.raise_for_status()
    if _declared_too_large(response):
        return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > _MAX_AVATAR_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _new_client(concurrency: int = 1) -> httpx2.AsyncClient:
    """
    Return a client for downloads that closes each connection after use.

    The connections are opened to an address, not to a name. A second host at the same address would
    otherwise reuse the connection of the first, and nobody would check its certificate.
    """
    limits = httpx2.Limits(max_connections=concurrency, max_keepalive_connections=0)
    return httpx2.AsyncClient(limits=limits)


def download_avatar_bytes_sync(url: str, request_timeout: float = 15) -> bytes | None:
    """
    Download one photo from code that is not async.

    See :func:`_download_avatar_bytes_async`.
    """

    async def _download() -> bytes | None:
        async with _new_client() as client:
            return await _download_avatar_bytes_async(client, url, request_timeout)

    return asyncio.run(_download())


async def _download_avatar_bytes_async(
    client: httpx2.AsyncClient,
    url: str,
    request_timeout: float = 15,
) -> bytes | None:
    """
    Download *url* via :mod:`httpx2`, capped at ``_MAX_AVATAR_BYTES`` and ``_MAX_DOWNLOAD_SECONDS``.

    Streams the body so an oversized (or non-image) response is aborted without being fully
    buffered. Follows up to ``_MAX_REDIRECTS`` redirects, checking each target. Returns ``None`` on
    any HTTP error, unsafe URL, too many redirects, or when a cap is exceeded.
    """
    try:
        async with asyncio.timeout(_MAX_DOWNLOAD_SECONDS):
            for _ in range(_MAX_REDIRECTS + 1):
                answer = await _request(client, url, request_timeout)
                if not isinstance(answer, str):
                    return answer
                url = answer
    except TimeoutError, httpx2.HTTPError, httpx2.InvalidURL:
        return None
    return None


async def _request(
    client: httpx2.AsyncClient, url: str, request_timeout: float
) -> bytes | str | None:
    """
    Send one request for *url*: return the body, the address of a redirect, or None.

    Tries the next address of the host when it cannot connect to one. A name often has an IPv6 and
    an IPv4 address, and a container often has no way out over IPv6.

    Waiting for a free connection has no timeout. The caller limits how many downloads run at once,
    and time spent queueing says nothing about the server.

    Asks ``has_redirect_location`` rather than ``is_redirect``, which is true for a 3xx without a
    Location header too. Reading that missing header raised a KeyError no caller catches. A 3xx
    without one goes to ``_read_capped`` instead, whose ``raise_for_status`` turns it into None.
    """
    limits = httpx2.Timeout(request_timeout, pool=None)
    for address in await _public_addresses(url):
        try:
            async with client.stream(
                "GET", **_pinned_request(url, address), timeout=limits, follow_redirects=False
            ) as response:
                if response.has_redirect_location:
                    return _redirect_target(url, response)
                return await _read_capped(response)
        except httpx2.ConnectError, httpx2.ConnectTimeout:
            continue
    return None


# ---------------------------------------------------------------------------
# Async prefetch
# ---------------------------------------------------------------------------


async def _prefetch_avatar_urls(urls: set[str], cache_dir: Path, concurrency: int = 8) -> None:
    """
    Download all *urls* concurrently (bounded by *concurrency*) into both caches.

    A semaphore holds the rest back before they start. Started all at once, the later ones used up
    their timeout in the queue for a connection and failed without ever being sent.
    """
    slots = asyncio.Semaphore(concurrency)

    async def _fetch(client: httpx2.AsyncClient, url: str) -> None:
        if get_cached_avatar_bytes(cache_dir, url) is not None:
            return
        try:
            async with slots:
                data = await _download_avatar_bytes_async(client, url)
            if data is not None:
                save_avatar_bytes(cache_dir, url, data)
        except Exception as exc:
            warnings.warn(f"Avatar prefetch failed: {exc!s}", stacklevel=2)

    async with _new_client(concurrency) as client:
        await asyncio.gather(*(_fetch(client, u) for u in urls))


def prefetch_avatar_urls(urls: set[str], cache_dir: Path, concurrency: int = 8) -> None:
    """Run :func:`_prefetch_avatar_urls` synchronously via :func:`asyncio.run`."""
    asyncio.run(_prefetch_avatar_urls(urls, cache_dir, concurrency))


# ---------------------------------------------------------------------------
# Submission-level prefetch
# ---------------------------------------------------------------------------


def prefetch_avatars_for_submissions(
    submissions: Sequence[Submission],
    ctx: ImportContext,
) -> None:
    """
    Extract unique avatar URLs from accepted/confirmed *submissions* and prefetch.

    No-op when ``ctx.skip_images`` is ``True``.
    """
    if ctx.skip_images:
        return

    urls: set[str] = set()
    for sub in submissions:
        if getattr(sub, "state", None) not in {State.accepted, State.confirmed}:
            continue
        for sp in getattr(sub, "speakers", None) or []:
            url = getattr(sp, "avatar_url", None) or ""
            if url:
                urls.add(url)

    if urls:
        prefetch_avatar_urls(urls, get_avatar_cache_dir())
