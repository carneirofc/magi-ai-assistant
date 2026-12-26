"""Request guards shared by the HTTP surfaces (`channels/api.py`, `channels/admin.py`).

A surface with no bearer token trusts whoever can reach it, so it must not be
reachable through a browser: any web page can send requests to localhost, and a
page can point its own DNS name at it. `BrowserOriginGuard` closes both paths
while keeping local and LAN use working. `BodyLimit` caps what one request can
make the process hold in memory.
"""

import ipaddress
import secrets
from collections.abc import Collection, Sequence
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from magi.core.config import ChannelName, Config

_PRIVATE_SUFFIXES = (".localhost", ".local", ".lan", ".home.arpa", ".internal", ".test")
LOOPBACK_ORIGIN_REGEX = (
    r"[a-z][a-z0-9+.-]*://(localhost|[a-z0-9.-]+\.localhost|127(\.\d{1,3}){3}|\[::1\])(:\d{1,5})?"
)


def token_matches(presented: str, expected: str) -> bool:
    return secrets.compare_digest(presented.encode(), expected.encode())


def is_loopback_host(host: str) -> bool:
    name = host.strip("[]").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def unauthenticated_exposures(cfg: Config, channels: Collection[ChannelName]) -> list[str]:
    """One line per served surface that binds beyond loopback without its token."""
    admin_mounted = cfg.admin_enabled and "api" in channels
    surfaces = (
        ("api" in channels, "api", cfg.api_host, cfg.api_auth_token, "API_AUTH_TOKEN"),
        (
            admin_mounted,
            "admin (on the api)",
            cfg.api_host,
            cfg.admin_auth_token,
            "ADMIN_AUTH_TOKEN",
        ),
        ("admin" in channels, "admin", cfg.admin_host, cfg.admin_auth_token, "ADMIN_AUTH_TOKEN"),
    )
    return [
        f"{label} binds {host} with no {token_name}"
        for served, label, host, token, token_name in surfaces
        if served and not token and not is_loopback_host(host)
    ]


def _split_authority(authority: str) -> tuple[str, str]:
    try:
        parts = urlsplit(f"//{authority}")
        return (parts.hostname or "").rstrip("."), parts.netloc.lower()
    except ValueError:
        return "", ""


def _is_unspoofable_host(host: str) -> bool:
    """A name no public DNS record can point here: an IP literal, a bare
    machine/service name, or a private-use suffix."""
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(_PRIVATE_SUFFIXES)
    return True


class BrowserOriginGuard:
    """Refuses requests to a tokenless surface that a foreign web page could have
    caused: an unknown public `Host` name or a cross-origin `Origin`."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        trusted_hosts: Sequence[str] = (),
        allowed_origins: Sequence[str] = (),
    ) -> None:
        self._app = app
        self._trusted_hosts = {host.lower() for host in trusted_hosts}
        self._allow_loopback_origins = "*" in allowed_origins
        self._allowed_origins = {o.lower().rstrip("/") for o in allowed_origins if o != "*"}

    def _refusal(self, headers: Headers) -> str | None:
        host, authority = _split_authority(headers.get("host", ""))
        if not (_is_unspoofable_host(host) or host in self._trusted_hosts):
            return "unrecognised Host; set a bearer token or list it in api_trusted_hosts"
        origin = headers.get("origin")
        if origin is None or self._origin_allowed(origin.lower(), authority):
            return None
        return "cross-origin request; set a bearer token or list it in api_cors_origins"

    def _origin_allowed(self, origin: str, authority: str) -> bool:
        if origin in self._allowed_origins:
            return True
        _, _, origin_authority = origin.partition("://")
        origin_host, origin_netloc = _split_authority(origin_authority)
        if origin_netloc and origin_netloc == authority:
            return True
        return self._allow_loopback_origins and is_loopback_host(origin_host)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = self._refusal(Headers(scope=scope))
            if refusal is not None:
                await JSONResponse({"detail": refusal}, status_code=403)(scope, receive, send)
                return
        await self._app(scope, receive, send)


class BodyLimit:
    """Refuses request bodies over `max_bytes`, declared or streamed."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdecimal() and int(declared) > self._max_bytes:
            await JSONResponse({"detail": "request body too large"}, status_code=413)(
                scope, receive, send
            )
            return
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self._max_bytes:
                raise HTTPException(status_code=413, detail="request body too large")
            return message

        await self._app(scope, limited_receive, send)
