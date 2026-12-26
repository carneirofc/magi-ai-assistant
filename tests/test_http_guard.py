"""Who may reach an HTTP surface that has no bearer token, and how much they may send."""

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from magi.channels import registry
from magi.channels.http_guard import (
    BodyLimit,
    BrowserOriginGuard,
    token_matches,
    unauthenticated_exposures,
)
from magi.cli.doctor import check_channels
from magi.core.config import Config, config, configure, derive


def _guarded(**options: list[str]) -> TestClient:
    app = FastAPI()
    app.add_middleware(BrowserOriginGuard, **options)

    @app.post("/act")
    def act() -> dict[str, bool]:
        return {"done": True}

    return TestClient(app)


def _status(client: TestClient, **headers: str) -> int:
    return client.post("/act", headers=headers).status_code


@pytest.mark.parametrize(
    "host",
    ["localhost:8000", "127.0.0.1:8000", "[::1]:8000", "192.168.1.20:8000", "magi:8000", "pc.lan"],
)
def test_local_and_lan_hosts_are_served(host: str) -> None:
    assert _status(_guarded(), Host=host) == 200


@pytest.mark.parametrize("host", ["rebound.example.com:8000", "", "127.0.0.1.example.com"])
def test_public_dns_names_are_refused(host: str) -> None:
    assert _status(_guarded(), Host=host) == 403


def test_a_listed_public_name_is_served() -> None:
    assert _status(_guarded(trusted_hosts=["Magi.Example.com"]), Host="magi.example.com") == 200


@pytest.mark.parametrize("origin", ["https://example.com", "null", "http://localhost:5173"])
def test_foreign_origins_are_refused(origin: str) -> None:
    assert _status(_guarded(), Host="localhost:8000", Origin=origin) == 403


def test_same_origin_and_listed_origins_are_served() -> None:
    client = _guarded(allowed_origins=["https://app.example.com"])
    assert _status(client, Host="localhost:8000", Origin="http://localhost:8000") == 200
    assert _status(client, Host="localhost:8000", Origin="https://app.example.com") == 200


def test_wildcard_origin_only_covers_loopback() -> None:
    client = _guarded(allowed_origins=["*"])
    assert _status(client, Host="localhost:8000", Origin="http://localhost:5173") == 200
    assert _status(client, Host="localhost:8000", Origin="tauri://localhost") == 200
    assert _status(client, Host="localhost:8000", Origin="https://example.com") == 403
    assert _status(client, Host="localhost:8000", Origin="null") == 403


def test_body_limit_covers_declared_and_streamed_bodies() -> None:
    app = FastAPI()
    app.add_middleware(BodyLimit, max_bytes=8)

    @app.post("/echo")
    async def echo(request: Request) -> int:
        return len(await request.body())

    client = TestClient(app)
    assert client.post("/echo", content=b"12345678").json() == 8
    assert client.post("/echo", content=b"123456789").status_code == 413
    assert client.post("/echo", content=iter([b"12345", b"6789"])).status_code == 413


def test_token_comparison_accepts_non_ascii() -> None:
    assert token_matches("sécret", "sécret")
    assert not token_matches("sécret", "secret")


def _exposed(**overrides: object) -> Config:
    tokens = {"api_auth_token": None, "admin_auth_token": None}
    return derive(config, **{"api_host": "0.0.0.0", "admin_enabled": True, **tokens, **overrides})


def test_every_tokenless_network_surface_is_named() -> None:
    assert len(unauthenticated_exposures(_exposed(), ["api"])) == 2
    only_admin = unauthenticated_exposures(_exposed(api_auth_token="t"), ["api"])
    assert only_admin == ["admin (on the api) binds 0.0.0.0 with no ADMIN_AUTH_TOKEN"]
    assert not unauthenticated_exposures(_exposed(api_host="127.0.0.1"), ["api"])
    assert not unauthenticated_exposures(
        _exposed(api_auth_token="t", admin_auth_token="t"), ["api"]
    )


def test_gateway_refuses_a_tokenless_network_bind_unless_accepted() -> None:
    configure(api_host="0.0.0.0", api_auth_token=None)
    with pytest.raises(registry.ChannelConfigError, match="API_AUTH_TOKEN"):
        registry.resolve_channels(["api"])
    configure(api_allow_unauthenticated=True)
    assert registry.resolve_channels(["api"]) == ["api"]


def test_doctor_fails_on_a_tokenless_network_bind() -> None:
    def statuses(cfg: Config) -> set[str]:
        return {c.status for c in check_channels(cfg) if c.name == "network auth"}

    assert statuses(_exposed()) == {"fail"}
    assert statuses(_exposed(api_allow_unauthenticated=True)) == {"warn"}


def test_container_overlay_still_starts_without_tokens() -> None:
    from magi.core.config_file import load_config_file

    overlay = Path(__file__).parents[1] / "docker" / "magi.docker.yaml"
    configure(**load_config_file(overlay), api_auth_token=None, admin_auth_token=None)
    assert registry.resolve_channels(["api"]) == ["api"]
