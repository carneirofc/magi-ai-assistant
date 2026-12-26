"""Fetching URLs the app did not choose (SSRF guard).

The model, a chat user, or a page the model read can all supply a URL, and this
process sits on a network they cannot reach. `fetch` is the one way to load such
a URL: every hop is resolved here, refused unless each address is public, and
connected to the exact address that was checked, so neither a redirect nor a
second DNS answer can lead it inside. Redirects, time and size are capped.

Private targets are reachable on purpose only: `config.http_trusted_origins`,
`config.http_allow_private_hosts`, or an origin the calling code vouches for.
"""

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Collection
from typing import Final
from urllib.parse import urlsplit

import httpx

from magi.core.config import config

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_MAX_REDIRECTS: Final = 5
_NAT64_PREFIX: Final = ipaddress.ip_network("64:ff9b::/96")
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
_PORTABLE_HEADERS: Final = frozenset(
    {"accept", "accept-encoding", "accept-language", "connection", "host", "user-agent"}
)


class BlockedAddressError(httpx.RequestError):
    """The URL leads to an address this process must not contact."""


class ResponseTooLargeError(httpx.RequestError):
    """The body passed the caller's limit; `response` has status and headers only."""

    def __init__(self, response: httpx.Response, limit: int) -> None:
        super().__init__(f"response exceeds {limit} bytes", request=response.request)
        self.response = response
        self.limit = limit


def origin_of(url: str) -> str:
    """`scheme://host:port`, normalised; empty when the URL has none."""
    try:
        parts = urlsplit(url)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return ""
    if not parts.hostname or port is None:
        return ""
    return f"{parts.scheme}://{parts.hostname}:{port}"


def is_public_address(address: IPAddress) -> bool:
    """Whether `address`, and any IPv4 address it embeds, is on the public internet."""
    if isinstance(address, ipaddress.IPv6Address):
        embedded = [address.ipv4_mapped, address.sixtofour, *(address.teredo or ())]
        if address in _NAT64_PREFIX:
            embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        if any(inner is not None and not is_public_address(inner) for inner in embedded):
            return False
        if address.ipv4_mapped is not None:
            return True
    return address.is_global and not address.is_multicast


async def resolve(host: str) -> list[IPAddress]:
    infos = await asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM)
    found = [ipaddress.ip_address(str(info[4][0]).partition("%")[0]) for info in infos]
    return list(dict.fromkeys(found))


def _is_seanime_image_proxy(url: str) -> bool:
    return (
        origin_of(url) == origin_of(config.seanime_base_url)
        and urlsplit(url).path == "/api/v1/image-proxy"
    )


def _is_trusted(url: str, method: str, vouched_origins: Collection[str]) -> bool:
    if config.http_allow_private_hosts:
        return True
    if method == "GET" and _is_seanime_image_proxy(url):
        return True
    configured = {origin_of(origin) for origin in config.http_trusted_origins}
    return origin_of(url) in configured.union(vouched_origins)


async def checked_addresses(
    url: httpx.URL, method: str = "GET", vouched_origins: Collection[str] = ()
) -> list[IPAddress]:
    """The addresses `url` may be fetched from; raises when any is off limits."""
    request = httpx.Request(method, url)
    try:
        addresses = await resolve(url.host)
    except (OSError, UnicodeError) as exc:
        raise httpx.ConnectError(f"could not resolve {url.host!r}", request=request) from exc
    if not addresses:
        raise httpx.ConnectError(f"could not resolve {url.host!r}", request=request)
    if not _is_trusted(str(url), method, vouched_origins):
        for address in addresses:
            if not is_public_address(address):
                raise BlockedAddressError(
                    f"{url.host!r} resolves to a non-public address", request=request
                )
    return addresses


class _PinnedTransport(httpx.AsyncBaseTransport):
    """Connects each request to an address that passed `checked_addresses`."""

    def __init__(self, vouched_origins: Collection[str]) -> None:
        self._vouched_origins = vouched_origins
        self._inner = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        addresses = await checked_addresses(request.url, request.method, self._vouched_origins)
        failure: httpx.TransportError | None = None
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=str(address)),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": request.url.host},
            )
            try:
                return await self._inner.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                failure = exc
        raise failure or httpx.ConnectError("no address to connect to", request=request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_transport(vouched_origins: Collection[str]) -> httpx.AsyncBaseTransport:
    return _PinnedTransport(vouched_origins)


async def _read_capped(response: httpx.Response, max_bytes: int) -> httpx.Response:
    headers = httpx.Headers(
        [(k, v) for k, v in response.headers.multi_items() if k.lower() != "content-encoding"]
    )
    body = bytearray()
    chunks: AsyncIterator[bytes] = response.aiter_bytes()
    async for chunk in chunks:
        body += chunk
        if len(body) > max_bytes:
            bare = httpx.Response(response.status_code, headers=headers, request=response.request)
            raise ResponseTooLargeError(bare, max_bytes)
    return httpx.Response(
        response.status_code, headers=headers, content=bytes(body), request=response.request
    )


def _next_hop(request: httpx.Request, response: httpx.Response) -> httpx.Request | None:
    """The redirect to follow, or None to hand `response` back as it is. The
    caller's headers and body stay with the origin they were meant for."""
    following = response.next_request
    if following is None or following.url.scheme not in _DEFAULT_PORTS:
        return None
    if origin_of(str(following.url)) == origin_of(str(request.url)):
        return following
    if following.method not in ("GET", "HEAD"):
        return None
    for name in list(following.headers):
        if name.lower() not in _PORTABLE_HEADERS:
            del following.headers[name]
    return following


async def fetch(
    url: str,
    *,
    max_bytes: int,
    timeout_s: float,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    content: bytes | None = None,
    vouched_origins: Collection[str] = (),
) -> httpx.Response:
    """Load `url` and return the final response with its body read.

    `timeout_s` bounds each network step and, times three, the whole exchange.
    Raises `httpx.HTTPError` (or `httpx.InvalidURL`) on failure; HTTP error
    statuses are returned, not raised."""
    async with httpx.AsyncClient(
        timeout=timeout_s, transport=build_transport(vouched_origins), follow_redirects=False
    ) as client:
        request = client.build_request(method, url, headers=headers, params=params, content=content)
        try:
            async with asyncio.timeout(timeout_s * 3):
                for _ in range(_MAX_REDIRECTS + 1):
                    response = await client.send(request, stream=True)
                    try:
                        following = _next_hop(request, response)
                        if following is None:
                            return await _read_capped(response, max_bytes)
                    finally:
                        await response.aclose()
                    request = following
        except TimeoutError as exc:
            raise httpx.ReadTimeout("the exchange took too long", request=request) from exc
        raise httpx.TooManyRedirects("too many redirects", request=request)
