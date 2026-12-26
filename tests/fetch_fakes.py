"""Stand-ins for the network under `magi.core.safe_fetch`."""

import ipaddress
from types import ModuleType

import httpx
import pytest

from magi.core import safe_fetch
from magi.core.safe_fetch import ResponseTooLargeError

PUBLIC_ADDRESS = "93.184.215.14"


def patch_fetch(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    response: object = None,
    raise_exc: Exception | None = None,
) -> None:
    """Replace `module.fetch` with one that returns `response` or raises."""

    async def fake_fetch(url: str, *, max_bytes: int, **_: object) -> object:
        if raise_exc is not None:
            raise raise_exc
        if len(getattr(response, "content", b"")) > max_bytes:
            bare = httpx.Response(200, request=httpx.Request("GET", url))
            raise ResponseTooLargeError(bare, max_bytes)
        return response

    monkeypatch.setattr(module, "fetch", fake_fetch)


def patch_dns(monkeypatch: pytest.MonkeyPatch, **addresses: str) -> None:
    """Names resolve per `addresses` (dots written as `_`), others to a public address."""
    table = {name.replace("_", "."): address for name, address in addresses.items()}

    async def fake_resolve(host: str) -> list[safe_fetch.IPAddress]:
        try:
            return [ipaddress.ip_address(host)]
        except ValueError:
            return [ipaddress.ip_address(table.get(host, PUBLIC_ADDRESS))]

    monkeypatch.setattr(safe_fetch, "resolve", fake_resolve)
