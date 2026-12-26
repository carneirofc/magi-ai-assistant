"""The http_get / http_request tools over the guarded fetcher."""

import httpx
from agno.tools.function import Function
from pydantic import BaseModel

import magi.agent.tools.http as http_tools
from tests.fetch_fakes import patch_dns, patch_fetch


class _Data(BaseModel):
    status_code: int | None = None
    body_omitted: bool | None = None


class _Reply(BaseModel):
    success: bool
    message: str
    data: _Data


async def _call(tool: Function, **arguments: str) -> _Reply:
    assert tool.entrypoint is not None
    result = await tool.entrypoint(**arguments)
    return _Reply.model_validate_json(result.model_dump_json())


async def test_blocked_targets_are_refused_with_the_reason(monkeypatch):
    patch_dns(monkeypatch, inside_example="10.0.0.5")
    got = await _call(http_tools.http_get, url="http://inside.example/")
    sent = await _call(http_tools.http_request, url="http://inside.example/", method="POST")
    for result in (got, sent):
        assert result.success is False and "non-public address" in result.message


async def test_oversized_response_reports_status_without_a_body(monkeypatch):
    big = httpx.Response(200, content=b"x" * (http_tools._MAX_BYTES + 1))
    patch_fetch(monkeypatch, http_tools, response=big)
    result = await _call(http_tools.http_request, url="https://example.com/big")
    assert result.data.body_omitted is True and result.data.status_code == 200
    got = await _call(http_tools.http_get, url="https://example.com/big")
    assert got.success is False and "too large" in got.message
