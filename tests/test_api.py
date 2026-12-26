"""Tests for the HTTP API channel (channels.api).

`create_app` is a pure factory over an injected `ConversationService`, so these
run against a fake service — no model, no Discord, no filesystem. Focus: the
wire contract (paths, bodies, validation) and the bearer-token gate.
"""

import base64

import httpx
from fastapi.testclient import TestClient

from magi.channels import api as api_module
from magi.channels.api import create_app
from magi.core.config import config, configure
from magi.core.conversation import (
    ConversationDelta,
    ConversationMood,
    ConversationReasoning,
    ConversationReply,
    ConversationToolCall,
    ConversationToolResult,
)
from magi.core.types import JSON_VALUE
from tests.fetch_fakes import patch_dns, patch_fetch


class _FakeConversation:
    """ConversationService stand-in recording what the app called."""

    def __init__(self, reply: ConversationReply | None = None):
        self.reply = reply or ConversationReply(text="the answer")
        self.calls: list[tuple] = []
        self.last_media: dict | None = None

    async def handle(self, *, user_id, session_id, text, media=None, extra_context=""):
        self.calls.append(("handle", user_id, session_id, text))
        self.last_media = media
        return self.reply

    async def handle_stream(self, *, user_id, session_id, text, media=None, extra_context=""):
        self.calls.append(("handle_stream", user_id, session_id, text))
        self.last_media = media
        for chunk in ("the ", "answer"):
            yield ConversationDelta(text=chunk)
        yield self.reply

    def flush(self, user_id, session_id):
        self.calls.append(("flush", user_id, session_id))
        return 7

    def context_stats(self, user_id, session_id):
        self.calls.append(("context_stats", user_id, session_id))
        return {"est_tokens": 42, "sections": {}}


def _client(reply=None, auth_token=None, **options):
    conversation = _FakeConversation(reply)
    return TestClient(create_app(conversation, auth_token=auth_token, **options)), conversation


def test_healthz_is_open():
    client, _ = _client(auth_token="secret")
    assert client.get("/healthz").json() == {"status": "ok"}


def test_post_message_runs_a_turn_and_returns_the_reply():
    client, conversation = _client()

    resp = client.post("/v1/sessions/win-1/messages", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200
    assert resp.json() == {
        "text": "the answer",
        "reasoning": None,
        "is_error": False,
        "media": [],
        "usage": None,
        "mood": None,
    }
    assert conversation.calls == [("handle", "api:u1", "win-1", "hi")]


def test_reply_media_is_serialized_on_the_wire():
    """Inline bytes ride as base64, by-reference media as its URL."""
    import base64

    from agno.media import Audio, Image

    reply = ConversationReply(
        text="here you go",
        images=(Image(content=b"png-bytes", mime_type="image/png"),),
        audio=(Audio(url="https://cdn.example/x.mp3", mime_type="audio/mpeg"),),
    )
    client, _ = _client(reply)

    resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})

    media = resp.json()["media"]
    assert len(media) == 2
    image = next(m for m in media if m["kind"] == "image")
    assert base64.b64decode(image["data_base64"]) == b"png-bytes"
    assert image["mime_type"] == "image/png" and image["url"] is None
    audio = next(m for m in media if m["kind"] == "audio")
    assert audio["url"] == "https://cdn.example/x.mp3" and audio["data_base64"] is None


def test_usage_is_serialized_on_the_wire():
    """Token accounting rides the reply when the run reported metrics."""
    from magi.core.conversation import ConversationUsage

    reply = ConversationReply(
        text="hi",
        usage=ConversationUsage(
            input_tokens=120,
            output_tokens=30,
            total_tokens=150,
            cached_tokens=64,
            reasoning_tokens=10,
            context_window=8192,
        ),
    )
    client, _ = _client(reply)

    resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})

    assert resp.json()["usage"] == {
        "input_tokens": 120,
        "output_tokens": 30,
        "total_tokens": 150,
        "cached_tokens": 64,
        "reasoning_tokens": 10,
        "context_window": 8192,
    }


def test_error_reply_travels_in_band_as_200():
    reply = ConversationReply(text="sorry, that failed", is_error=True)
    client, _ = _client(reply)

    resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200
    assert resp.json()["is_error"] is True


def test_empty_text_is_rejected():
    client, conversation = _client()

    resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": ""})

    assert resp.status_code == 422
    assert conversation.calls == []


# --- bot identity (read-only; managed via the admin surface) -----------------
_PNG_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M8AAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def _identity_client(auth_token=None):
    """A client whose fake conversation exposes a real IdentityStore over a temp
    root (the chat identity routes read `conversation.memory.store.identity`)."""
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    from magi.core.identity import IdentityStore

    store = IdentityStore(Path(tempfile.mkdtemp()))
    conversation = _FakeConversation()
    conversation.memory = SimpleNamespace(store=SimpleNamespace(identity=store))
    return TestClient(create_app(conversation, auth_token=auth_token)), store


def test_identity_read_is_empty_by_default():
    client, _ = _identity_client()

    body = client.get("/v1/identity").json()

    assert body["display_name"] == "" and body["description"] == ""
    assert body["has_avatar"] is False and body["avatar_mime"] is None
    assert body["version"]
    assert client.get("/v1/identity/avatar").status_code == 404


def test_identity_read_reflects_configured_profile():
    client, store = _identity_client()
    store.set_fields(display_name="Alyssa", description="calm")
    store.set_avatar(_PNG_1x1, "image/png", "a.png")

    body = client.get("/v1/identity").json()

    assert body["display_name"] == "Alyssa" and body["description"] == "calm"
    assert body["has_avatar"] is True and body["avatar_mime"] == "image/png"
    av = client.get("/v1/identity/avatar")
    assert av.status_code == 200
    assert av.headers["content-type"].startswith("image/png")
    assert av.content == _PNG_1x1


def test_identity_read_requires_auth_when_token_set():
    client, _ = _identity_client(auth_token="secret")
    assert client.get("/v1/identity").status_code == 401
    ok = client.get("/v1/identity", headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    """SSE frames as (event, payload) pairs."""
    frames = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        frames.append((lines["event"], JSON_VALUE.validate_json(lines["data"])))
    return frames


def test_stream_emits_deltas_then_done():
    client, conversation = _client()

    resp = client.post("/v1/sessions/win-1/messages/stream", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert _parse_sse(resp.text) == [
        ("delta", {"text": "the "}),
        ("delta", {"text": "answer"}),
        (
            "done",
            {
                "text": "the answer",
                "reasoning": None,
                "is_error": False,
                "media": [],
                "usage": None,
                "mood": None,
            },
        ),
    ]
    assert conversation.calls == [("handle_stream", "api:u1", "win-1", "hi")]


class _RichStreamConversation(_FakeConversation):
    """Stream that also emits reasoning + tool observability events."""

    async def handle_stream(self, *, user_id, session_id, text, media=None, extra_context=""):
        self.calls.append(("handle_stream", user_id, session_id, text))
        self.last_media = media
        yield ConversationReasoning(text="hmm")
        yield ConversationToolCall(call_id="c1", name="web_search", args={"q": "x"})
        yield ConversationToolResult(call_id="c1", result="hit", is_error=False)
        yield ConversationDelta(text="the answer")
        yield self.reply


def test_stream_emits_reasoning_and_tool_frames():
    conversation = _RichStreamConversation()
    client = TestClient(create_app(conversation))

    resp = client.post("/v1/sessions/s/messages/stream", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200
    assert _parse_sse(resp.text) == [
        ("reasoning", {"text": "hmm"}),
        ("tool_call", {"id": "c1", "name": "web_search", "args": {"q": "x"}}),
        ("tool_result", {"id": "c1", "result": "hit", "is_error": False}),
        ("delta", {"text": "the answer"}),
        (
            "done",
            {
                "text": "the answer",
                "reasoning": None,
                "is_error": False,
                "media": [],
                "usage": None,
                "mood": None,
            },
        ),
    ]


def test_stream_requires_bearer_token_when_configured():
    client, conversation = _client(auth_token="secret")

    resp = client.post("/v1/sessions/s/messages/stream", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 401
    assert conversation.calls == []


def test_flush_closes_the_session():
    client, conversation = _client()

    resp = client.post("/v1/sessions/win-1/flush", json={"user_id": "u1"})

    assert resp.status_code == 200
    assert resp.json() == {"dropped_turns": 7}
    assert conversation.calls == [("flush", "api:u1", "win-1")]


def test_context_stats_passthrough():
    client, conversation = _client()

    resp = client.get("/v1/sessions/win-1/context", params={"user_id": "u1"})

    assert resp.status_code == 200
    assert resp.json()["est_tokens"] == 42
    assert conversation.calls == [("context_stats", "api:u1", "win-1")]


def test_v1_requires_bearer_token_when_configured():
    client, conversation = _client(auth_token="secret")
    body = {"user_id": "u1", "text": "hi"}

    assert client.post("/v1/sessions/s/messages", json=body).status_code == 401
    assert (
        client.post(
            "/v1/sessions/s/messages", json=body, headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
    assert conversation.calls == []

    ok = client.post(
        "/v1/sessions/s/messages", json=body, headers={"Authorization": "Bearer secret"}
    )
    assert ok.status_code == 200


def test_no_token_configured_means_open_v1():
    client, _ = _client(auth_token=None)

    resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200


# --- CORS (browser clients) --------------------------------------------------
def test_no_cors_headers_without_origins():
    """Default app returns no CORS headers — same-origin / non-browser only."""
    client, _ = _client()
    resp = client.post(
        "/v1/sessions/s/messages",
        json={"user_id": "u1", "text": "hi"},
        headers={"Origin": "https://app.example.com"},
    )
    assert "access-control-allow-origin" not in resp.headers


def test_cors_headers_present_when_origins_configured():
    client, _ = _client(auth_token="secret", cors_origins=["*"])
    client.headers["Authorization"] = "Bearer secret"

    # Preflight: the browser asks before the real request.
    preflight = client.options(
        "/v1/sessions/s/messages",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "*"

    # Actual request also carries the allow-origin header.
    resp = client.post(
        "/v1/sessions/s/messages",
        json={"user_id": "u1", "text": "hi"},
        headers={"Origin": "https://app.example.com"},
    )
    assert resp.headers["access-control-allow-origin"] == "*"


def test_tokenless_api_refuses_foreign_web_pages_despite_wildcard_cors():
    client, conversation = _client(cors_origins=["*"])
    path, body = "/v1/sessions/s/messages", {"user_id": "u1", "text": "hi"}

    foreign = client.post(path, json=body, headers={"Origin": "https://app.example.com"})
    assert foreign.status_code == 403 and conversation.calls == []
    assert "access-control-allow-origin" not in foreign.headers

    local = client.post(path, json=body, headers={"Origin": "http://localhost:5173"})
    assert local.status_code == 200
    assert local.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_oversized_message_is_refused():
    client, _ = _client(max_body_bytes=64)
    body = {"user_id": "u1", "text": "x" * 100}
    assert client.post("/v1/sessions/s/messages", json=body).status_code == 413


# --- MCP toolkit lifecycle ---------------------------------------------------
class _FakeToolkit:
    """Stands in for an agno MCP toolkit; records connect/close."""

    def __init__(self) -> None:
        self.events: list[str] = []

    async def connect(self) -> None:
        self.events.append("connect")

    async def close(self) -> None:
        self.events.append("close")


def test_mcp_toolkits_connect_at_startup_and_close_at_shutdown():
    toolkit = _FakeToolkit()
    app = create_app(_FakeConversation(), mcp_toolkits=[toolkit])

    # The lifespan runs on context enter/exit of the TestClient.
    with TestClient(app) as client:
        assert toolkit.events == ["connect"]
        client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})
    assert toolkit.events == ["connect", "close"]


def test_mcp_connect_failure_does_not_crash_startup():
    class _Boom(_FakeToolkit):
        async def connect(self) -> None:  # type: ignore[override]
            raise RuntimeError("seanime mcp unreachable")

    app = create_app(_FakeConversation(), mcp_toolkits=[_Boom()])
    with TestClient(app) as client:
        resp = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"})
        assert resp.status_code == 200


# --- Admin surface mounted alongside (config.admin_enabled) ------------------
def test_admin_app_not_mounted_by_default():
    """Without `admin_app`, nothing falls through — an unknown path 404s same as
    any other app, it doesn't accidentally reach an admin surface."""
    client, _ = _client()
    assert client.get("/admin/v1/knowledge/documents").status_code == 404


def test_admin_app_is_reachable_through_the_merged_app_when_given():
    """`admin_app`, when given, is mounted so its own routes are reachable
    through the SAME app/port — one process for both surfaces."""
    from fastapi import FastAPI

    admin = FastAPI()

    @admin.get("/admin/v1/ping")
    def _ping() -> dict:
        return {"admin": "pong"}

    app = create_app(_FakeConversation(), admin_app=admin)
    client = TestClient(app)

    assert client.get("/admin/v1/ping").json() == {"admin": "pong"}


def test_api_own_routes_take_priority_over_the_mounted_admin_app():
    """A path the api app itself defines (e.g. /healthz) is never shadowed by the
    mounted admin app, even if the admin app defines the same path."""
    from fastapi import FastAPI

    admin = FastAPI()

    @admin.get("/healthz")
    def _admin_healthz() -> dict:
        return {"status": "admin-should-not-win"}

    app = create_app(_FakeConversation(), admin_app=admin)
    client = TestClient(app)

    assert client.get("/healthz").json() == {"status": "ok"}


# --- OpenAI-compatible shim (stock chat UIs) ---------------------------------
def test_models_advertises_one_model():
    client, _ = _client()
    body = client.get("/v1/models").json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["chatbot"]


def test_chat_completions_forwards_only_the_last_user_turn():
    """OpenAI clients resend the whole transcript; memory carries the history, so
    only the latest user message is forwarded."""
    client, conversation = _client()

    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "chatbot",
            "messages": [
                {"role": "system", "content": "be nice"},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi there"},
                {"role": "user", "content": "what's up"},
            ],
        },
    )

    assert resp.status_code == 200
    out = resp.json()
    assert out["object"] == "chat.completion"
    assert out["choices"][0]["message"] == {"role": "assistant", "content": "the answer"}
    assert out["choices"][0]["finish_reason"] == "stop"
    # Only the last user message reaches the brain.
    assert conversation.calls[0][0] == "handle"
    assert conversation.calls[0][3] == "what's up"


def test_chat_completions_array_content_is_flattened():
    client, conversation = _client()

    client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": [{"type": "text", "text": "from parts"}]}]},
    )

    assert conversation.calls[0][3] == "from parts"


def test_chat_completions_derives_a_stable_session_from_the_first_message():
    """Same chat (same first user message) → same server session across turns;
    an explicit X-Session-Id overrides the derivation."""
    client, conversation = _client()

    def session_of(messages, headers=None):
        conversation.calls.clear()
        client.post("/v1/chat/completions", json={"messages": messages}, headers=headers or {})
        return conversation.calls[0][2]

    first = session_of([{"role": "user", "content": "open"}])
    again = session_of(
        [
            {"role": "user", "content": "open"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "more"},
        ]
    )
    assert first == again  # stable across the chat's turns
    other = session_of([{"role": "user", "content": "different opener"}])
    assert other != first
    forced = session_of([{"role": "user", "content": "open"}], headers={"X-Session-Id": "exact"})
    assert forced == "exact"


def test_chat_completions_scopes_user_from_field_and_header():
    client, conversation = _client()

    client.post(
        "/v1/chat/completions",
        json={"user": "field-user", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert conversation.calls[0][1] == "api:field-user"

    conversation.calls.clear()
    client.post(
        "/v1/chat/completions",
        json={"user": "field-user", "messages": [{"role": "user", "content": "hi"}]},
        headers={"X-User-Id": "header-user"},
    )
    assert conversation.calls[0][1] == "api:header-user"  # header wins


def test_chat_completions_defaults_user_to_openai_when_unset():
    """No `user` field and no `X-User-Id` header: falls back to the constant
    "openai", still namespaced under the api platform."""
    client, conversation = _client()

    client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})

    assert conversation.calls[0][1] == "api:openai"


def test_chat_completions_rejects_no_user_message():
    client, conversation = _client()
    resp = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "system", "content": "only system"}]},
    )
    assert resp.status_code == 400
    assert conversation.calls == []


def test_chat_completions_folds_reply_media_into_markdown():
    from agno.media import Image

    reply = ConversationReply(
        text="here you go",
        images=(Image(url="https://cdn.example/x.png", mime_type="image/png"),),
    )
    client, _ = _client(reply)

    resp = client.post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "pic"}]}
    )

    content = resp.json()["choices"][0]["message"]["content"]
    assert "here you go" in content
    assert "![image](https://cdn.example/x.png)" in content


def _parse_data_sse(body: str) -> list:
    """OpenAI stream frames (bare `data:` lines) as parsed payloads / the [DONE] marker."""
    out = []
    for block in body.strip().split("\n\n"):
        data = block.split("data: ", 1)[1]
        out.append(data if data == "[DONE]" else JSON_VALUE.validate_json(data))
    return out


def test_chat_completions_streams_openai_chunks():
    client, conversation = _client()

    resp = client.post(
        "/v1/chat/completions",
        json={"stream": True, "messages": [{"role": "user", "content": "hi"}]},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _parse_data_sse(resp.text)
    assert frames[-1] == "[DONE]"
    assert frames[0]["choices"][0]["delta"] == {"role": "assistant"}
    contents = [
        f["choices"][0]["delta"].get("content") for f in frames[1:-1] if isinstance(f, dict)
    ]
    assert "".join(c for c in contents if c) == "the answer"
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"
    assert conversation.calls[0][0] == "handle_stream"


def test_chat_completions_requires_bearer_token_when_configured():
    client, conversation = _client(auth_token="secret")
    resp = client.post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}
    )
    assert resp.status_code == 401
    assert conversation.calls == []
    assert client.get("/v1/models").status_code == 401


# --- inbound images (client → agent) -----------------------------------------
_PNG_B64 = base64.b64encode(b"\x89PNGfake").decode()


def test_native_message_accepts_inbound_image_base64():
    client, conversation = _client()

    resp = client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "what is this",
            "images": [{"data_base64": _PNG_B64, "mime_type": "image/png"}],
        },
    )

    assert resp.status_code == 200
    images = conversation.last_media["images"]
    assert len(images) == 1
    assert images[0].content == b"\x89PNGfake"
    assert images[0].mime_type == "image/png"
    assert images[0].format == "png"


def test_native_message_decodes_data_uri_in_url():
    client, conversation = _client()

    client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "look",
            "images": [{"url": f"data:image/jpeg;base64,{_PNG_B64}"}],
        },
    )

    img = conversation.last_media["images"][0]
    assert img.content == b"\x89PNGfake"
    assert img.mime_type == "image/jpeg"


def test_native_message_passes_http_url_by_reference(monkeypatch):
    patch_dns(monkeypatch)
    client, conversation = _client()

    client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "look",
            "images": [{"url": "https://cdn.example/p.png"}],
        },
    )

    img = conversation.last_media["images"][0]
    assert img.url == "https://cdn.example/p.png"
    assert img.content is None


def test_native_message_allows_image_only_turn():
    client, conversation = _client()

    resp = client.post(
        "/v1/sessions/s/messages",
        json={"user_id": "u1", "text": "", "images": [{"data_base64": _PNG_B64}]},
    )

    assert resp.status_code == 200
    assert conversation.calls[0][3] == ""
    assert len(conversation.last_media["images"]) == 1


# --- inbound files (client → agent) ------------------------------------------
_TXT_B64 = base64.b64encode(b"hello file").decode()


def test_native_message_accepts_inbound_file_base64():
    client, conversation = _client()

    resp = client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "read this",
            "files": [{"data_base64": _TXT_B64, "mime_type": "text/plain", "filename": "note.txt"}],
        },
    )

    assert resp.status_code == 200
    files = conversation.last_media["files"]
    assert len(files) == 1
    assert files[0].content == b"hello file"
    assert files[0].mime_type == "text/plain"
    assert files[0].format == "plain"
    assert files[0].filename == "note.txt"


def test_inbound_urls_pointing_inside_are_dropped(monkeypatch):
    patch_dns(monkeypatch, inside_example="10.0.0.5")
    client, conversation = _client()
    inside = [{"url": "http://inside.example/x"}]

    client.post(
        "/v1/sessions/s/messages",
        json={"user_id": "u1", "text": "look", "images": inside, "files": inside},
    )

    assert conversation.last_media == {}


def test_native_message_downloads_a_file_http_url(monkeypatch):
    document = httpx.Response(
        200,
        content=b"%PDF",
        headers={"content-type": "application/pdf"},
        request=httpx.Request("GET", "https://cdn.example/doc.pdf"),
    )
    patch_fetch(monkeypatch, api_module, response=document)
    client, conversation = _client()

    client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "read",
            "files": [{"url": "https://cdn.example/doc.pdf", "mime_type": "application/pdf"}],
        },
    )

    f = conversation.last_media["files"][0]
    assert f.url is None and f.content == b"%PDF" and f.filename == "doc.pdf"


def test_native_message_allows_file_only_turn():
    client, conversation = _client()

    resp = client.post(
        "/v1/sessions/s/messages",
        json={"user_id": "u1", "text": "", "files": [{"data_base64": _TXT_B64}]},
    )

    assert resp.status_code == 200
    assert conversation.calls[0][3] == ""
    assert len(conversation.last_media["files"]) == 1


def test_native_message_carries_both_images_and_files():
    client, conversation = _client()

    client.post(
        "/v1/sessions/s/messages",
        json={
            "user_id": "u1",
            "text": "both",
            "images": [{"data_base64": _PNG_B64}],
            "files": [{"data_base64": _TXT_B64, "filename": "n.txt"}],
        },
    )

    assert len(conversation.last_media["images"]) == 1
    assert len(conversation.last_media["files"]) == 1


def test_chat_completions_forwards_inbound_image():
    client, conversation = _client()

    resp = client.post(
        "/v1/chat/completions",
        json={
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what's this"},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{_PNG_B64}"},
                        },
                    ],
                }
            ]
        },
    )

    assert resp.status_code == 200
    assert conversation.calls[0][3] == "what's this"
    img = conversation.last_media["images"][0]
    assert img.content == b"\x89PNGfake"
    assert img.mime_type == "image/png"


def test_chat_completions_allows_image_only_message():
    client, conversation = _client()

    resp = client.post(
        "/v1/chat/completions",
        json={
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{_PNG_B64}"},
                        }
                    ],
                }
            ]
        },
    )

    assert resp.status_code == 200
    assert conversation.calls[0][3] == ""
    assert len(conversation.last_media["images"]) == 1


# --- mood (pre-reply pass; issue #25) -----------------------------------------
class _MoodStreamConversation(_FakeConversation):
    """Stream that leads with the turn's mood, the way the real service does."""

    async def handle_stream(self, *, user_id, session_id, text, media=None, extra_context=""):
        self.calls.append(("handle_stream", user_id, session_id, text))
        yield ConversationMood(mood="wry")
        yield ConversationDelta(text="the answer")
        yield ConversationReply(text="the answer", mood="wry")


def test_stream_mood_rides_an_early_meta_frame_and_the_done_frame():
    conversation = _MoodStreamConversation()
    client = TestClient(create_app(conversation))

    resp = client.post("/v1/sessions/s/messages/stream", json={"user_id": "u1", "text": "hi"})

    assert resp.status_code == 200
    frames = _parse_sse(resp.text)
    assert frames[0] == ("meta", {"mood": "wry", "vocab_version": config.mood_vocab_version})
    assert frames[1] == ("delta", {"text": "the answer"})
    assert frames[-1][0] == "done" and frames[-1][1]["mood"] == "wry"


def test_post_message_reply_carries_mood_on_the_wire():
    client, _ = _client(reply=ConversationReply(text="ok", mood="warm"))

    body = client.post("/v1/sessions/s/messages", json={"user_id": "u1", "text": "hi"}).json()

    assert body["mood"] == "warm"


def test_identity_advertises_the_mood_vocabulary_when_enabled():
    client, _ = _identity_client()
    old_enabled, old_vocab = config.mood_enabled, config.mood_vocabulary
    configure(mood_enabled=True, mood_vocabulary={"neutral": "flat", "wry": "dry"})
    try:
        body = client.get("/v1/identity").json()
    finally:
        configure(mood_enabled=old_enabled, mood_vocabulary=old_vocab)

    assert body["moods"] == ["neutral", "wry"]
    assert body["mood_vocab_version"] == config.mood_vocab_version


def test_identity_moods_empty_when_the_pass_is_off():
    client, _ = _identity_client()

    body = client.get("/v1/identity").json()

    assert body["moods"] == []


# --- expression pack on the chat surface (issue #26) ---------------------------
def test_identity_lists_expressions_and_serves_by_mood():
    client, store = _identity_client()
    store.set_avatar(_PNG_1x1, "image/png", "face.png")
    store.set_expression("wry", _PNG_1x1, "image/png", "wry.png")

    body = client.get("/v1/identity").json()
    assert set(body["expressions"]) == {"neutral", "wry"}
    assert body["expressions"]["wry"]["mime"] == "image/png"
    assert body["expressions"]["wry"]["version"]

    by_mood = client.get("/v1/identity/avatar?mood=wry")
    assert by_mood.status_code == 200
    assert by_mood.headers["content-type"].startswith("image/png")

    # neutral aliases the avatar slot; a missing mood is a 404 (client falls
    # back to its bundled art); a malformed key is a 422.
    assert client.get("/v1/identity/avatar?mood=neutral").content == _PNG_1x1
    assert client.get("/v1/identity/avatar?mood=focused").status_code == 404
    assert client.get("/v1/identity/avatar?mood=..%2Fevil").status_code == 422


# --- greeting turn (assistant-initiated; issue #31) ----------------------------
class _GreetConversation(_FakeConversation):
    async def greet_stream(self, *, user_id, session_id, instruction, extra_context=""):
        self.calls.append(("greet_stream", user_id, session_id))
        self.instruction = instruction
        yield ConversationMood(mood="warm")
        yield ConversationDelta(text="hey, you're back")
        yield ConversationReply(text="hey, you're back", mood="warm")


def test_greet_streams_with_mood_and_no_user_message():
    conversation = _GreetConversation()
    client = TestClient(create_app(conversation))

    resp = client.post("/v1/sessions/s/greet", json={"user_id": "u1"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _parse_sse(resp.text)
    assert frames[0][0] == "meta" and frames[0][1]["mood"] == "warm"
    assert frames[-1][0] == "done" and frames[-1][1]["mood"] == "warm"
    assert conversation.calls == [("greet_stream", "api:u1", "s")]
    # The instruction carries the greet policy + the local clock.
    assert "Local time:" in conversation.instruction


def test_greet_requires_bearer_token_when_configured():
    conversation = _GreetConversation()
    client = TestClient(create_app(conversation, auth_token="secret"))

    assert client.post("/v1/sessions/s/greet", json={"user_id": "u1"}).status_code == 401


# --- self-scoped memory read (issue #27) ---------------------------------------
def test_memory_facts_returns_the_users_durable_facts():
    from types import SimpleNamespace

    conversation = _FakeConversation()
    seen: list[tuple] = []

    def scoped(user_id, session_id):
        seen.append((user_id, session_id))
        return SimpleNamespace(
            long_term_facts=SimpleNamespace(
                read=lambda: [
                    {"id": "f1", "text": "Prefers dark roast", "ts": "2026-07-01"},
                    {"id": "f2", "text": "", "ts": ""},  # blank facts are dropped
                ]
            )
        )

    conversation.memory = SimpleNamespace(store=SimpleNamespace(scoped=scoped))
    client = TestClient(create_app(conversation))

    body = client.get("/v1/memory/facts?user_id=u1").json()

    assert body == {"facts": [{"text": "Prefers dark roast", "ts": "2026-07-01"}]}
    assert seen == [("api:u1", "_self")]  # scoped to the requesting user only


def test_memory_facts_requires_bearer_token_when_configured():
    client, _ = _client(auth_token="secret")
    assert client.get("/v1/memory/facts?user_id=u1").status_code == 401


# --- auto-title pass (issue #30) ------------------------------------------------
def test_title_route_returns_the_pass_result():
    async def fake_title(text: str):
        assert "how do I" in text
        return "Docker build questions"

    conversation = _FakeConversation()
    client = TestClient(create_app(conversation, title_fn=fake_title))

    body = client.post("/v1/title", json={"text": "how do I fix my docker build"}).json()

    assert body == {"title": "Docker build questions"}


def test_title_route_null_when_pass_unusable():
    async def fake_title(text: str):
        return None

    client = TestClient(create_app(_FakeConversation(), title_fn=fake_title))
    assert client.post("/v1/title", json={"text": "hi"}).json() == {"title": None}


def test_title_route_503_without_a_pass():
    client, _ = _client()
    assert client.post("/v1/title", json={"text": "hi"}).status_code == 503


# --- voice sidecars (/v1/tts, /v1/stt) --------------------------------------------
class _FakeVoice:
    """VoiceService stand-in: fixed answers, records what the app asked."""

    def __init__(self, tts=True, stt=True):
        self.tts_enabled = tts
        self.stt_enabled = stt
        self.calls: list[tuple] = []

    async def synthesize(self, text, mood=None):
        self.calls.append(("synthesize", text, mood))
        return b"mp3-bytes", "audio/mpeg"

    async def transcribe(self, data, *, filename, mime, language=None):
        self.calls.append(("transcribe", data, filename, mime))
        from magi.core.voice import Transcription

        return Transcription(text="heard you", language="en", duration=1.5)


def test_tts_speaks_text_with_the_reply_mood():
    voice = _FakeVoice()
    client = TestClient(create_app(_FakeConversation(), voice=voice))

    resp = client.post("/v1/tts", json={"text": "hello there", "mood": "wry"})

    assert resp.status_code == 200
    assert resp.content == b"mp3-bytes"
    assert resp.headers["content-type"].startswith("audio/mpeg")
    assert voice.calls == [("synthesize", "hello there", "wry")]


def test_tts_503_when_no_sidecar_is_wired():
    client, _ = _client()
    assert client.post("/v1/tts", json={"text": "hi"}).status_code == 503

    client = TestClient(create_app(_FakeConversation(), voice=_FakeVoice(tts=False)))
    assert client.post("/v1/tts", json={"text": "hi"}).status_code == 503


def test_tts_requires_bearer_token_when_configured():
    client = TestClient(create_app(_FakeConversation(), auth_token="secret", voice=_FakeVoice()))
    assert client.post("/v1/tts", json={"text": "hi"}).status_code == 401


def test_tts_maps_sidecar_failures_onto_http():
    from magi.core.voice import VoiceUnavailable, VoiceUpstreamError

    class _DownVoice(_FakeVoice):
        async def synthesize(self, text, mood=None):
            raise VoiceUnavailable("tts sidecar unreachable")

    class _BrokenVoice(_FakeVoice):
        async def synthesize(self, text, mood=None):
            raise VoiceUpstreamError("tts sidecar answered 500")

    client = TestClient(create_app(_FakeConversation(), voice=_DownVoice()))
    assert client.post("/v1/tts", json={"text": "hi"}).status_code == 503

    client = TestClient(create_app(_FakeConversation(), voice=_BrokenVoice()))
    assert client.post("/v1/tts", json={"text": "hi"}).status_code == 502


def test_stt_transcribes_an_uploaded_recording():
    voice = _FakeVoice()
    client = TestClient(create_app(_FakeConversation(), voice=voice))

    resp = client.post("/v1/stt", files={"file": ("clip.ogg", b"opus-bytes", "audio/ogg")})

    assert resp.status_code == 200
    assert resp.json() == {"text": "heard you", "language": "en", "duration": 1.5}
    assert voice.calls == [("transcribe", b"opus-bytes", "clip.ogg", "audio/ogg")]


def test_stt_503_when_no_sidecar_is_wired():
    client, _ = _client()
    resp = client.post("/v1/stt", files={"file": ("a.webm", b"x", "audio/webm")})
    assert resp.status_code == 503

    client = TestClient(create_app(_FakeConversation(), voice=_FakeVoice(stt=False)))
    resp = client.post("/v1/stt", files={"file": ("a.webm", b"x", "audio/webm")})
    assert resp.status_code == 503


def test_stt_rejects_an_empty_upload():
    client = TestClient(create_app(_FakeConversation(), voice=_FakeVoice()))
    resp = client.post("/v1/stt", files={"file": ("a.webm", b"", "audio/webm")})
    assert resp.status_code == 400


def test_identity_advertises_voice_capabilities():
    """One identity fetch tells a client whether the deployment can speak/hear."""
    conversation = _FakeConversation()
    import tempfile
    from types import SimpleNamespace

    from magi.core.identity import IdentityStore

    store = IdentityStore(tempfile.mkdtemp())
    conversation.memory = SimpleNamespace(store=SimpleNamespace(identity=store))

    client = TestClient(create_app(conversation))
    body = client.get("/v1/identity").json()
    assert (body["tts_enabled"], body["stt_enabled"]) == (False, False)

    client = TestClient(create_app(conversation, voice=_FakeVoice(tts=True, stt=False)))
    body = client.get("/v1/identity").json()
    assert (body["tts_enabled"], body["stt_enabled"]) == (True, False)
