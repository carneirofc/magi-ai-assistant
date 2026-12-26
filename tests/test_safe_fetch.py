"""The guarded fetcher: which addresses it contacts, and what it carries across hops."""

import ipaddress
from collections.abc import AsyncIterator, Callable
from urllib.parse import quote

import httpx
import pytest

from magi.core import safe_fetch
from magi.core.config import config, configure
from magi.core.safe_fetch import (
    BlockedAddressError,
    ResponseTooLargeError,
    checked_addresses,
    fetch,
    is_public_address,
)
from tests.fetch_fakes import PUBLIC_ADDRESS, patch_dns

type Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], list[httpx.Request]]:
    """Answer every connection with `handler`; returns the requests as sent out."""

    def install(handler: Handler) -> list[httpx.Request]:
        sent: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return handler(request)

        monkeypatch.setattr(
            safe_fetch.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(record)
        )
        return sent

    return install


async def _get(url: str, **options: object) -> httpx.Response:
    return await fetch(url, **{"max_bytes": 1000, "timeout_s": 5.0, **options})  # pyright: ignore[reportArgumentType]  # test shorthand


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
        "64:ff9b::a00:1",
    ],
)
def test_internal_addresses_are_not_public(address: str) -> None:
    assert not is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", [PUBLIC_ADDRESS, "2606:4700::1111", "64:ff9b::101:101"])
def test_internet_addresses_are_public(address: str) -> None:
    assert is_public_address(ipaddress.ip_address(address))


async def test_connects_to_the_checked_address_under_the_original_name(monkeypatch, serve) -> None:
    patch_dns(monkeypatch)
    sent = serve(lambda _: httpx.Response(200, text="hello"))
    response = await _get("https://site.example/page")
    assert response.text == "hello"
    assert sent[0].url.host == PUBLIC_ADDRESS
    assert sent[0].headers["host"] == "site.example"
    assert sent[0].extensions["sni_hostname"] == "site.example"


async def test_redirect_to_an_internal_host_is_blocked(monkeypatch, serve) -> None:
    patch_dns(monkeypatch, inside_example="10.0.0.5")
    sent = serve(lambda _: httpx.Response(302, headers={"location": "http://inside.example/"}))
    with pytest.raises(BlockedAddressError):
        await _get("https://site.example/")
    assert len(sent) == 1


async def test_caller_headers_stay_with_their_origin(monkeypatch, serve) -> None:
    patch_dns(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "other.example":
            return httpx.Response(200)
        return httpx.Response(302, headers={"location": "https://other.example/"})

    sent = serve(handler)
    await _get("https://site.example/", headers={"X-Api-Key": "k", "User-Agent": "ua"})
    assert sent[0].headers["x-api-key"] == "k"
    assert "x-api-key" not in sent[1].headers and sent[1].headers["user-agent"] == "ua"


async def test_a_body_is_not_replayed_to_another_origin(monkeypatch, serve) -> None:
    patch_dns(monkeypatch)
    sent = serve(lambda _: httpx.Response(307, headers={"location": "https://other.example/"}))
    response = await _get("https://site.example/", method="POST", content=b"payload")
    assert response.status_code == 307 and len(sent) == 1


async def test_redirect_loops_end(monkeypatch, serve) -> None:
    patch_dns(monkeypatch)
    serve(lambda _: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(httpx.TooManyRedirects):
        await _get("https://site.example/")


async def test_reading_stops_at_the_limit(monkeypatch, serve) -> None:
    patch_dns(monkeypatch)
    produced: list[int] = []

    async def endless() -> AsyncIterator[bytes]:
        while True:
            produced.append(1)
            yield b"x" * 400

    serve(lambda _: httpx.Response(200, content=endless()))
    with pytest.raises(ResponseTooLargeError):
        await _get("https://site.example/")
    assert len(produced) == 3


async def test_configured_origin_is_reachable_but_only_that_one() -> None:
    configure(http_trusted_origins=["http://127.0.0.1:8188"])
    assert await checked_addresses(httpx.URL("http://127.0.0.1:8188/view"))
    with pytest.raises(BlockedAddressError):
        await checked_addresses(httpx.URL("http://127.0.0.1:8189/view"))


async def test_seanime_image_proxy_is_the_only_open_seanime_path() -> None:
    proxied = quote("https://example.com/x.jpg", safe="")
    proxy = httpx.URL(f"{config.seanime_base_url}/api/v1/image-proxy?url={proxied}")
    assert await checked_addresses(proxy)
    with pytest.raises(BlockedAddressError):
        await checked_addresses(proxy, "POST")
    with pytest.raises(BlockedAddressError):
        await checked_addresses(httpx.URL(f"{config.seanime_base_url}/api/v1/status"))
