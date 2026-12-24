"""Tests for the speaker-avatar download: size cap, address checks, and redirects."""

import asyncio
import contextlib
import ipaddress
import socket
from io import BytesIO
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest
from PIL import Image

from talks.management.commands._pretalx import avatars


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    import respx
    from pytest_django import Settings


pytestmark = pytest.mark.httpx2(assert_all_called=False)

_URL = "https://cdn.example.com/avatar.png"
_CDN_URL = "https://media.example.com/avatar.png"
_INTERNAL_URL = "https://intranet.example.com/avatar.png"
# Where a request for the URLs above really goes: to the address that was checked.
_URL_SENT = "https://93.184.215.14/avatar.png"
_CDN_URL_SENT = "https://93.184.215.15/avatar.png"
# Fake DNS, so the tests neither depend on the network nor on what example.com resolves to today.
_FAKE_DNS = {
    "cdn.example.com": "93.184.215.14",
    "media.example.com": "93.184.215.15",
    "intranet.example.com": "10.0.0.5",
}


def _fake_getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
    """Resolve IP literals to themselves and the names above to their fixed address."""
    try:
        address = str(ipaddress.ip_address(host))
    except ValueError:
        if host not in _FAKE_DNS:
            msg = f"unknown host {host}"
            raise OSError(msg) from None
        address = _FAKE_DNS[host]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route every lookup in this module, sync and through the event loop, to the fake DNS."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


@pytest.fixture(autouse=True)
def _empty_memory_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test its own memory cache, which otherwise lives as long as the process."""
    monkeypatch.setattr(avatars, "AVATAR_CACHE", {})


def _png() -> bytes:
    """Return the bytes of a small valid image."""
    buffer = BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_download_returns_bytes_within_cap(httpx2_mock: respx.Router) -> None:
    """A normally-sized image is downloaded and returned."""
    httpx2_mock.get(_URL_SENT).respond(200, content=b"tiny-image-bytes")
    assert avatars.download_avatar_bytes_sync(_URL) == b"tiny-image-bytes"


def test_download_rejects_oversized_body(
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body larger than the cap is rejected (returns None) instead of being buffered."""
    monkeypatch.setattr(avatars, "_MAX_AVATAR_BYTES", 4)
    httpx2_mock.get(_URL_SENT).respond(200, content=b"way-too-large")
    assert avatars.download_avatar_bytes_sync(_URL) is None


def test_download_returns_none_on_http_error(httpx2_mock: respx.Router) -> None:
    """A non-2xx response yields None rather than raising."""
    httpx2_mock.get(_URL_SENT).respond(404)
    assert avatars.download_avatar_bytes_sync(_URL) is None


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1/avatar.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.png",
        "http://[::1]/avatar.png",
        "http://localhost/avatar.png",
        "file:///etc/passwd",
        "ftp://cdn.example.com/avatar.png",
        # Multicast and NAT64 count as global in Python, but neither reaches a public web server.
        "http://224.0.0.1/avatar.png",
        "http://[ff0e::1]/avatar.png",
        "http://[64:ff9b::127.0.0.1]/avatar.png",
        "http://[64:ff9b::a9fe:a9fe]/latest/meta-data/",
        # Not in the fake DNS, so the lookup fails: there is nothing to check, so it is refused.
        "http://unknown.example.com/avatar.png",
    ],
)
def test_download_blocks_unsafe_avatar_urls(httpx2_mock: respx.Router, unsafe_url: str) -> None:
    """Loopback, private, link-local, and non-HTTP URLs are rejected before any request."""
    # A route that would answer, so the test fails if the URL gets through, not just on a refusal.
    anything = httpx2_mock.route().respond(200, content=b"bytes")
    assert avatars.download_avatar_bytes_sync(unsafe_url) is None
    assert not anything.called


def test_download_follows_a_redirect_to_a_public_host(httpx2_mock: respx.Router) -> None:
    """A redirect to a CDN is followed, so avatars served that way still download."""
    httpx2_mock.get(_URL_SENT).respond(302, headers={"location": _CDN_URL})
    httpx2_mock.get(_CDN_URL_SENT).respond(200, content=b"cdn-bytes")
    assert avatars.download_avatar_bytes_sync(_URL) == b"cdn-bytes"


def test_download_refuses_a_redirect_to_an_internal_host(httpx2_mock: respx.Router) -> None:
    """Each redirect target is checked, so a redirect cannot reach an internal address."""
    httpx2_mock.get(_URL_SENT).respond(302, headers={"location": _INTERNAL_URL})
    internal = httpx2_mock.route(host="10.0.0.5").respond(200, content=b"secret")
    assert avatars.download_avatar_bytes_sync(_URL) is None
    assert not internal.called


def test_download_gives_up_after_too_many_redirects(httpx2_mock: respx.Router) -> None:
    """A redirect loop ends with None instead of running forever."""
    httpx2_mock.get(_URL_SENT).respond(302, headers={"location": _URL})
    assert avatars.download_avatar_bytes_sync(_URL) is None


async def _download_async(url: str) -> bytes | None:
    async with httpx2.AsyncClient() as client:
        return await avatars._download_avatar_bytes_async(client, url)


def test_async_download_follows_a_redirect(httpx2_mock: respx.Router) -> None:
    """The async path follows redirects the same way."""
    httpx2_mock.get(_URL_SENT).respond(301, headers={"location": _CDN_URL})
    httpx2_mock.get(_CDN_URL_SENT).respond(200, content=b"cdn-bytes")
    assert asyncio.run(_download_async(_URL)) == b"cdn-bytes"


def test_async_download_blocks_an_internal_host(httpx2_mock: respx.Router) -> None:
    """The async check resolves through the event loop and still refuses internal addresses."""
    internal = httpx2_mock.route(host="10.0.0.5").respond(200, content=b"secret")
    assert asyncio.run(_download_async(_INTERNAL_URL)) is None
    assert not internal.called


def test_nat64_address_of_a_public_host_is_allowed() -> None:
    """On an IPv6-only network with DNS64, an IPv4-only CDN resolves into the NAT64 prefix."""
    assert avatars._all_global(
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::5db8:d70e", 0))]
    )


def test_empty_lookup_result_is_refused() -> None:
    """A lookup that returns no address leaves nothing to check, so the URL is not trusted."""
    assert avatars._all_global([]) is False


@pytest.mark.parametrize("status", [302, 307])
def test_redirect_status_without_location_returns_none(
    httpx2_mock: respx.Router, status: int
) -> None:
    """A redirect status with no Location header is a failed download, not a KeyError."""
    httpx2_mock.get(_URL_SENT).respond(status)
    assert avatars.download_avatar_bytes_sync(_URL) is None
    assert asyncio.run(_download_async(_URL)) is None


@pytest.mark.parametrize("url", ["http://a..b/avatar.png", "http://[broken/avatar.png"])
def test_a_malformed_url_is_a_failed_download(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """A host that cannot be parsed or encoded gives None, not an error that loses the card."""

    def _encode_like_the_real_one(host: str, *_args: Any, **_kwargs: Any) -> None:
        host.encode("idna")

    monkeypatch.setattr(socket, "getaddrinfo", _encode_like_the_real_one)

    assert avatars.download_avatar_bytes_sync(url) is None
    assert asyncio.run(_download_async(url)) is None


def test_a_redirect_to_an_invalid_url_is_a_failed_download(
    monkeypatch: pytest.MonkeyPatch, httpx2_mock: respx.Router
) -> None:
    """Httpx2 raises InvalidURL outside its HTTPError family, so it needs its own handling."""

    def _invalid(_url: str, _response: httpx2.Response) -> str:
        msg = "bad"
        raise httpx2.InvalidURL(msg)

    monkeypatch.setattr(avatars, "_redirect_target", _invalid)
    httpx2_mock.get(_URL_SENT).respond(302, headers={"location": _CDN_URL})

    assert avatars.download_avatar_bytes_sync(_URL) is None
    assert asyncio.run(_download_async(_URL)) is None


def test_the_request_goes_to_the_address_that_was_checked(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name whose second lookup gives an internal address (DNS rebinding) gains nothing."""
    answers = iter(["93.184.215.14"])

    def _rebinding(*_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        address = next(answers, "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding)
    route = httpx2_mock.get(_URL_SENT).respond(200, content=b"photo")

    assert avatars.download_avatar_bytes_sync(_URL) == b"photo"
    request = route.calls.last.request
    assert request.headers["host"] == "cdn.example.com"
    assert request.extensions["sni_hostname"] == "cdn.example.com"


def test_the_next_address_is_tried_when_one_cannot_be_reached(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container without IPv6 still gets a photo from a host that has both kinds of address."""
    both = ["2606:4700::1111", "93.184.215.14"]
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in both
        ],
    )
    unreachable = httpx2_mock.get("https://[2606:4700::1111]/avatar.png").mock(
        side_effect=httpx2.ConnectError("Network is unreachable")
    )
    httpx2_mock.get(_URL_SENT).respond(200, content=b"photo")

    assert avatars.download_avatar_bytes_sync(_URL) == b"photo"
    assert unreachable.called


@pytest.mark.parametrize("slow_part", ["headers", "body"])
def test_a_server_that_sends_byte_by_byte_is_given_up(
    monkeypatch: pytest.MonkeyPatch, slow_part: str
) -> None:
    """The timeout of httpx2 starts again with each byte, so the whole download has its own."""
    monkeypatch.setattr(avatars, "_MAX_DOWNLOAD_SECONDS", 0.2)

    async def _always_here(_url: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr(avatars, "_public_addresses", _always_here)

    async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        if slow_part == "body":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
        with contextlib.suppress(ConnectionError):
            for _ in range(100):
                writer.write(b"H" if slow_part == "headers" else b"x")
                await writer.drain()
                await asyncio.sleep(0.02)
        writer.close()

    async def _run() -> tuple[bytes | None, float]:
        server = await asyncio.start_server(_serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with avatars._new_client() as client:
            data = await avatars._download_avatar_bytes_async(
                client, f"http://photos.example.com:{port}/slow.png"
            )
        server.close()
        return data, loop.time() - started

    data, seconds = asyncio.run(_run())
    assert data is None
    assert seconds < 1.5  # noqa: PLR2004


@pytest.mark.parametrize(
    ("image_format", "accepted"), [("PNG", True), ("AVIF", True), ("TIFF", False), ("EPS", False)]
)
def test_only_the_formats_of_photos_are_opened(image_format: str, *, accepted: bool) -> None:
    """Pillow would start another program, Ghostscript, to read an EPS file."""
    buffer = BytesIO()
    Image.new("RGB", (20, 20)).save(buffer, image_format)
    assert avatars._is_image(buffer.getvalue()) is accepted


def test_forgetting_a_photo_never_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, settings: Settings
) -> None:
    """A file that cannot be deleted must not stop the deletion of the speaker."""
    settings.AVATAR_CACHE_DIR = tmp_path
    avatars.forget_avatar("")

    def _denied(_path: Path, *, missing_ok: bool) -> None:
        raise PermissionError(missing_ok)

    monkeypatch.setattr("pathlib.Path.unlink", _denied)
    with pytest.warns(UserWarning, match="Avatar cache delete failed"):
        avatars.forget_avatar(_URL)


class TestPrefetchAvatarUrls:
    """``prefetch_avatar_urls`` fills the cache with images, and only with images."""

    def test_images_are_cached_and_not_asked_for_again(
        self, httpx2_mock: respx.Router, tmp_path: Path
    ) -> None:
        """Each URL lands in memory and on disk, so a second run needs no request."""
        first = httpx2_mock.get(_URL_SENT).respond(200, content=_png())
        second = httpx2_mock.get(_CDN_URL_SENT).respond(200, content=_png())

        avatars.prefetch_avatar_urls({_URL, _CDN_URL}, tmp_path)
        avatars.AVATAR_CACHE.clear()
        avatars.prefetch_avatar_urls({_URL, _CDN_URL}, tmp_path)

        assert first.call_count == second.call_count == 1
        assert avatars.get_cached_avatar_bytes(tmp_path, _URL) == _png()

    def test_a_page_sent_instead_of_an_image_is_not_cached(
        self, httpx2_mock: respx.Router, tmp_path: Path
    ) -> None:
        """A 200 with HTML leaves no cache entry, so the next run tries again."""
        httpx2_mock.get(_URL_SENT).respond(200, content=b"<html>Please log in</html>")

        avatars.prefetch_avatar_urls({_URL}, tmp_path)

        assert avatars.get_cached_avatar_bytes(tmp_path, _URL) is None
        assert list(tmp_path.iterdir()) == []

    def test_a_page_cached_by_an_older_version_is_replaced(
        self, httpx2_mock: respx.Router, tmp_path: Path
    ) -> None:
        """A bad file already on disk counts as a miss and is overwritten."""
        avatars._url_to_cache_path(tmp_path, _URL).write_bytes(b"<html></html>")
        httpx2_mock.get(_URL_SENT).respond(200, content=_png())

        avatars.prefetch_avatar_urls({_URL}, tmp_path)

        assert avatars._url_to_cache_path(tmp_path, _URL).read_bytes() == _png()

    def test_waiting_for_a_slot_does_not_use_up_the_timeout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No more than *concurrency* downloads start, and queueing has no time limit."""
        running = peak = 0
        pool_timeouts: set[float | None] = set()

        async def _answer(request: httpx2.Request) -> httpx2.Response:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            pool_timeouts.add(request.extensions["timeout"]["pool"])
            await asyncio.sleep(0.01)
            running -= 1
            return httpx2.Response(200, content=_png())

        real_client = httpx2.AsyncClient
        monkeypatch.setattr(
            httpx2,
            "AsyncClient",
            lambda **_kwargs: real_client(transport=httpx2.MockTransport(_answer)),
        )
        urls = {f"{_URL}?n={n}" for n in range(6)}

        avatars.prefetch_avatar_urls(urls, tmp_path, concurrency=2)

        assert len(list(tmp_path.iterdir())) == len(urls)
        assert peak == 2  # noqa: PLR2004
        assert pool_timeouts == {None}


def test_a_body_without_a_declared_length_is_counted(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunked response names no length, so only the counter stops it."""
    monkeypatch.setattr(avatars, "_MAX_AVATAR_BYTES", 4)

    async def _chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"abc"

    httpx2_mock.get(_URL_SENT).mock(
        side_effect=lambda _request: httpx.Response(200, content=_chunks())
    )
    assert avatars.download_avatar_bytes_sync(_URL) is None
