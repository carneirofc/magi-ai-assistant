"""Credentials never reach a log line or a config listing."""

import time

import pytest

from magi.agent.hooks import tool_call_hook
from magi.cli import main
from magi.core.config import config, configure
from magi.core.redaction import redact, redact_text

PLANTED = "hunter2-planted"


@pytest.mark.parametrize(
    "text",
    [
        f"https://user:{PLANTED}@db.example/x",
        f"https://api.example/x?a=1&api_key={PLANTED}&b=2",
        f"https://s3.example/x?X-Amz-Signature={PLANTED}",
        f'{{"password": "{PLANTED}"}}',
        f"Authorization: Bearer {PLANTED}",
        f"grant=x&client_secret={PLANTED}",
    ],
)
def test_credentials_inside_text_are_masked(text):
    assert PLANTED not in redact_text(text)


@pytest.mark.parametrize(
    "value",
    [
        {"headers": {"X-Custom": PLANTED}},
        {"env": {"ANYTHING": PLANTED}},
        [{"nested": {"access_token": PLANTED}}],
        {"body": f'{{"token":"{PLANTED}"}}'},
    ],
)
def test_credentials_inside_structures_are_masked(value):
    assert PLANTED not in str(redact(value))


def test_ordinary_values_are_left_alone():
    plain = {
        "url": "https://example.com/a?page=2",
        "max_tokens": 5,
        "keyword": "x",
        "tokenizer": "bpe",
        "text": "basic tokens: author@example.com",
    }
    assert redact(plain) == plain


def test_redaction_is_linear_on_long_text():
    started = time.perf_counter()
    redact_text("secret-" * 20_000 + "://" + "a" * 100_000)
    assert time.perf_counter() - started < 2


async def test_tool_hook_does_not_log_credentials(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr("magi.agent.hooks.log_info", lines.append)

    async def http_request(**_: object) -> str:
        return f'{{"access_token": "{PLANTED}"}}'

    arguments: dict[str, object] = {"headers": {"Authorization": f"Bearer {PLANTED}"}}
    result = await tool_call_hook("http_request", http_request, arguments)

    assert PLANTED in str(result)
    assert lines and PLANTED not in "".join(lines)


def test_config_listing_masks_nested_credentials(capsys):
    configure(
        mcp_servers=[{"name": "a", "headers": {"X-Auth": PLANTED}, "env": {"TOKEN": PLANTED}}],
        qdrant_url=f"http://user:{PLANTED}@localhost:6333",
    )
    assert PLANTED not in "".join(config.settings_lines())
    for key in ("mcp_servers", "qdrant_url"):
        assert main(["config", "get", key]) == 0
    assert PLANTED not in capsys.readouterr().out
