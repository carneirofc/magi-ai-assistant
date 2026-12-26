"""HTTP API channel — the standalone integration point for external clients.

Serves the same brain as Discord over plain HTTP/JSON (FastAPI), so any client —
a desktop app, a web UI, another service — can talk to the agent with standard
tooling. v1 is deliberately small and session-scoped, mirroring the
`ConversationService` surface one-to-one:

    GET  /healthz                                   liveness probe (no auth)
    POST /v1/sessions/{session_id}/messages         run one turn, return the reply
    POST /v1/sessions/{session_id}/messages/stream  same turn, streamed over SSE
    POST /v1/sessions/{session_id}/flush            close the session (fold + wipe)
    GET  /v1/sessions/{session_id}/context          context size stats

Alongside the native contract, an OpenAI-compatible shim lets off-the-shelf chat
UIs (Open WebUI, LibreChat, ...) talk to the same brain with zero custom code:

    GET  /v1/models                                 advertise one model id
    POST /v1/chat/completions                       OpenAI chat completions (+ stream)

The shim bridges a stateless wire format onto a stateful brain: OpenAI clients
resend the whole transcript each call, but the agent keeps its own session
memory, so only the *last user message* is forwarded — the rest is carried by
memory. OpenAI carries no session id, so one is derived from a stable hash of the
chat's first user message (same chat → same server session); pass `X-Session-Id`
(and `X-User-Id`) to be exact. The `user` field, when sent, scopes memory.
Inbound `image_url` parts (uploads arrive as `data:` URIs) are forwarded for the
agent to see; replies have no media slot in that format, so reply media is folded
back into the message text as markdown. See `create_app` for the mapping.

The two message endpoints are interchangeable per request — same body, same brain,
same memory semantics; the client picks whole-reply JSON or SSE. The SSE stream
emits `delta` events (`{"text": chunk}`) while the model produces text, then one
terminal `done` event carrying the full `MessageReply` JSON — the authoritative
result (render it over the assembled deltas; errors arrive as `done` with
`is_error: true`).

`user_id` scopes memory and `session_id` scopes the conversation — the client
owns both ids (a desktop app might use its install id + one session per window).
Auth: when `API_AUTH_TOKEN` is set, /v1 requires `Authorization: Bearer <token>`.
Browser clients: set `api_cors_origins` so the service returns CORS headers for
those web origins. "*" is honoured only when a token is set; without one it
means "any loopback origin", because nothing else would stop a web page from
calling the service (see `channels/http_guard.py`).

If a team member talks to Seanime over MCP (`seanime_use_mcp`), the app opens
that MCP connection at startup and closes it at shutdown via the FastAPI
lifespan, so the session is warm before the first request.

Two factories, mirroring the other channel:

  - `create_app(conversation, auth_token)` — pure, fully injected (what tests use)
  - `build_api_app(db)` — composition root wiring the real stack from config

Media flows both ways. Replies carry media the agent delivered — each item is a
kind + mime type + either a base64 payload or a URL. Requests may carry inbound
images for the agent to see: `images[]` on the native message body, or OpenAI
`image_url` content parts on the shim. Inline bytes (base64 / `data:` URIs) are
decoded so a local backend can see them; plain http(s) URLs pass by reference.
"""

import base64
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from agno.db.base import BaseDb
from agno.media import File, Image
from agno.utils.log import log_info, log_warning
from fastapi import Depends, FastAPI, Header, HTTPException, Query, UploadFile
from fastapi import File as FormFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, model_validator

from magi.agent.introspect import TeamSnapshot, build_snapshot
from magi.channels.gateway import scoped_user_id
from magi.channels.http_guard import (
    LOOPBACK_ORIGIN_REGEX,
    BodyLimit,
    BrowserOriginGuard,
    token_matches,
)
from magi.core.config import DEFAULT_MAX_BODY_BYTES, config
from magi.core.conversation import (
    ConversationDelta,
    ConversationMood,
    ConversationReasoning,
    ConversationReply,
    ConversationService,
    ConversationStreamEvent,
    ConversationToolCall,
    ConversationToolResult,
)
from magi.core.safe_fetch import checked_addresses, fetch
from magi.core.voice import VoiceService, VoiceUnavailable, VoiceUpstreamError

# This channel's namespace for `scoped_user_id` (ADR 0003) — the native
# contract and the OpenAI-compatible shim below are one transport/platform,
# so both share it.
_PLATFORM = "api"
_FILE_FETCH_TIMEOUT_S = 30.0


def _scoped(user_id: str) -> str:
    return scoped_user_id(_PLATFORM, user_id)


# --- wire format (the public contract; version it, don't break it) -----------
class InboundImage(BaseModel):
    """An image the client sends for the agent to see. Exactly one of
    `data_base64` / `url` is set; a base64 `data:` URI may also ride in `url`."""

    mime_type: str | None = None
    url: str | None = None
    data_base64: str | None = None


class InboundFile(BaseModel):
    """A non-image file the client sends for the agent to see (pdf, txt, csv, …).
    Exactly one of `data_base64` / `url` is set; a base64 `data:` URI may also
    ride in `url`."""

    mime_type: str | None = None
    filename: str | None = None
    url: str | None = None
    data_base64: str | None = None


class GreetRequest(BaseModel):
    """Ask the assistant to open the conversation (see the /greet route)."""

    user_id: str = Field(min_length=1, description="Stable id of the end user (scopes memory).")


# The auto-title pass (magi/agent/title): opening text -> a short title or None.
# Injected like the mood pass so this module stays model-free.
TitleFn = Callable[[str], Awaitable[str | None]]


class TitleRequest(BaseModel):
    """Text to title (a conversation's opening exchange)."""

    text: str = Field(min_length=1)


class TitleOut(BaseModel):
    """A short model-made title; null when the pass produced nothing usable —
    the client keeps its derived title."""

    title: str | None = None


class SessionInfo(BaseModel):
    """One stored conversation in the server-side session archive."""

    id: str
    turns: int
    has_summary: bool = False
    last_ts: str | None = None
    preview: str = ""


class SessionsOut(BaseModel):
    sessions: list[SessionInfo] = Field(default_factory=list)


class TranscriptTurn(BaseModel):
    role: str = "?"
    content: str = ""
    ts: str | None = None


class TranscriptOut(BaseModel):
    """A stored session's live window + rolling summary. The window is capped
    (short_term_max), so older turns survive only through the summary."""

    turns: list[TranscriptTurn] = Field(default_factory=list)
    summary: str | None = None


class HistoryHit(BaseModel):
    """One match from the server-side history search (see FileMemoryStore
    .search_history): a transcript turn, a session summary, or an episode."""

    kind: str
    session_id: str | None = None
    role: str | None = None
    ts: str | None = None
    snippet: str = ""


class HistorySearchOut(BaseModel):
    hits: list[HistoryHit] = Field(default_factory=list)


class TtsRequest(BaseModel):
    """Text to speak (see the /v1/tts route). `mood` picks the per-mood style
    override (tts_mood_styles) — clients pass the mood the reply rode in on."""

    text: str = Field(min_length=1)
    mood: str | None = None


class TranscriptionOut(BaseModel):
    """What STT heard. `language`/`duration` only when the sidecar reports
    them; the text is the contract."""

    text: str
    language: str | None = None
    duration: float | None = None


class MemoryFact(BaseModel):
    """One durable fact the assistant keeps about a user (read-only here)."""

    text: str
    ts: str = ""


class SelfMemoryOut(BaseModel):
    """What the assistant durably remembers about one user — the companion's
    ambient memory panel. Edits stay on the admin surface."""

    facts: list[MemoryFact] = Field(default_factory=list)


class MessageRequest(BaseModel):
    user_id: str = Field(min_length=1, description="Stable id of the end user (scopes memory).")
    text: str = Field(
        default="", description="The user's message (optional when attachments are sent)."
    )
    images: list[InboundImage] = Field(
        default_factory=list, description="Images the agent should see this turn."
    )
    files: list[InboundFile] = Field(
        default_factory=list, description="Non-image files the agent should see this turn."
    )

    @model_validator(mode="after")
    def _require_content(self) -> MessageRequest:
        """A turn must carry something — text or at least one attachment."""
        if not self.text.strip() and not self.images and not self.files:
            raise ValueError("provide text or at least one attachment")
        return self


class MediaItem(BaseModel):
    """One piece of reply media. Exactly one of `data_base64` / `url` is set."""

    kind: str  # "image" | "video" | "audio" | "file"
    mime_type: str | None = None
    filename: str | None = None
    url: str | None = None
    data_base64: str | None = None


class Usage(BaseModel):
    """Token accounting for a handled turn (best-effort; see ConversationUsage)."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    context_window: int | None = None


class MessageReply(BaseModel):
    text: str
    reasoning: str | None = None
    is_error: bool = False
    media: list[MediaItem] = Field(default_factory=list)
    usage: Usage | None = None
    # The turn's delivery mood — one of the names IdentityOut.moods advertises.
    # None when the mood pass is off or the turn errored.
    mood: str | None = None


class ExpressionOut(BaseModel):
    """One mood's portrait in the expression pack (bytes served at
    `/v1/identity/avatar?mood=…`). `version` is a per-expression content hash —
    bust one cached portrait without refetching the pack."""

    mime: str
    version: str


class IdentityOut(BaseModel):
    """The bot's presented identity, read-only for the UI (the picture is served
    separately at `/v1/identity/avatar`). `version` moves whenever the operator
    edits it, so a client can bust its avatar cache. `moods` is the mood
    vocabulary this deployment streams (empty = mood pass off); clients map each
    name to expression art and treat unknown names as their neutral.
    `expressions` is the uploaded portrait pack, keyed by mood (`neutral` is the
    avatar slot); moods without an entry fall back to the client's bundled art."""

    display_name: str = ""
    description: str = ""
    has_avatar: bool = False
    avatar_mime: str | None = None
    version: str = ""
    moods: list[str] = Field(default_factory=list)
    mood_vocab_version: int = 1
    expressions: dict[str, ExpressionOut] = Field(default_factory=dict)
    # Voice capability flags (the /v1/tts and /v1/stt sidecars), riding the
    # identity payload for the same reason the moods do: one fetch tells a
    # client who the bot is AND what it can do — speak, hear, emote.
    tts_enabled: bool = False
    stt_enabled: bool = False


def _media_items(reply: ConversationReply) -> list[MediaItem]:
    """Serialize the reply's agno media objects onto the wire: inline bytes as
    base64, by-reference media as its URL; items with neither are dropped."""
    items: list[MediaItem] = []
    for kind, media_list in (
        ("image", reply.images),
        ("video", reply.videos),
        ("audio", reply.audio),
        ("file", reply.files),
    ):
        for m in media_list:
            content = getattr(m, "content", None)
            url = getattr(m, "url", None)
            if not isinstance(content, bytes) and not url:
                log_warning(f"reply media ({kind}) has no content or url; dropped")
                continue
            items.append(
                MediaItem(
                    kind=kind,
                    mime_type=getattr(m, "mime_type", None),
                    filename=getattr(m, "filename", None),
                    url=None if isinstance(content, bytes) else url,
                    data_base64=base64.b64encode(content).decode("ascii")
                    if isinstance(content, bytes)
                    else None,
                )
            )
    return items


def _usage_wire(reply: ConversationReply) -> Usage | None:
    """Serialize the reply's token accounting onto the wire, when present."""
    u = reply.usage
    if u is None:
        return None
    return Usage(
        input_tokens=u.input_tokens,
        output_tokens=u.output_tokens,
        total_tokens=u.total_tokens,
        cached_tokens=u.cached_tokens,
        reasoning_tokens=u.reasoning_tokens,
        context_window=u.context_window,
    )


def _to_wire(reply: ConversationReply) -> MessageReply:
    return MessageReply(
        text=reply.text,
        reasoning=reply.reasoning,
        is_error=reply.is_error,
        media=_media_items(reply),
        usage=_usage_wire(reply),
        mood=reply.mood,
    )


# --- inbound media (client → agent) ------------------------------------------
def _subtype(mime: str | None) -> str | None:
    """The subtype of a mime type, agno's `format` ("image/png" -> "png")."""
    return mime.split("/", 1)[1] if mime and "/" in mime else None


def _decode_data_uri(uri: str) -> tuple[bytes, str | None] | None:
    """`(bytes, mime)` for a base64 `data:` URI, or None if it isn't one/decodes."""
    if not uri.startswith("data:"):
        return None
    header, _, b64 = uri.partition(",")
    if not b64:
        return None
    mime = header[len("data:") :].split(";", 1)[0].strip() or None
    try:
        return base64.b64decode(b64), mime
    except ValueError:  # binascii.Error subclasses ValueError
        return None


def _inbound_image(url: str | None, data_base64: str | None, mime_type: str | None) -> Image | None:
    """Build an inbound agno Image from a client reference.

    Inline bytes (`data_base64`, or a `data:` URI in `url`) are decoded so any
    backend can see them — local llama-server can't fetch URLs. A plain http(s)
    URL is passed by reference for backends that do fetch.
    """
    if data_base64:
        try:
            content = base64.b64decode(data_base64)
        except ValueError:
            return None
        return Image(content=content, mime_type=mime_type, format=_subtype(mime_type))
    if url:
        decoded = _decode_data_uri(url)
        if decoded is not None:
            content, mime = decoded
            mime = mime_type or mime
            return Image(content=content, mime_type=mime, format=_subtype(mime))
        if url.lower().startswith(("http://", "https://")):
            return Image(url=url, mime_type=mime_type)
    return None


async def _public_images(images: Iterable[Image]) -> list[Image]:
    """`images` minus the by-reference ones that point inside our own network:
    some model backends make this process, or a neighbour, fetch the URL."""
    kept: list[Image] = []
    for image in images:
        if image.url:
            try:
                await checked_addresses(httpx.URL(image.url))
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                log_warning(f"api: dropping an inbound image URL ({exc})")
                continue
        kept.append(image)
    return kept


async def _inbound_file(
    url: str | None,
    data_base64: str | None,
    mime_type: str | None,
    filename: str | None,
) -> File | None:
    """Build an inbound agno File from a client reference (the non-image sibling
    of `_inbound_image`).

    Inline bytes (`data_base64`, or a `data:` URI in `url`) are decoded so any
    backend can see them; a plain http(s) URL is downloaded here, guarded, because
    the agent framework would otherwise fetch it unchecked.
    """
    if data_base64:
        try:
            content = base64.b64decode(data_base64)
        except ValueError:
            return None
        return File(
            content=content, mime_type=mime_type, format=_subtype(mime_type), filename=filename
        )
    if url:
        decoded = _decode_data_uri(url)
        if decoded is not None:
            content, mime = decoded
            mime = mime_type or mime
            return File(content=content, mime_type=mime, format=_subtype(mime), filename=filename)
        if url.lower().startswith(("http://", "https://")):
            return await _download_file(url, mime_type, filename)
    return None


async def _download_file(url: str, mime_type: str | None, filename: str | None) -> File | None:
    try:
        response = await fetch(
            url, max_bytes=config.api_max_body_bytes, timeout_s=_FILE_FETCH_TIMEOUT_S
        )
        response.raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        log_warning(f"api: dropping an inbound file URL ({type(exc).__name__})")
        return None
    served_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    mime = mime_type or served_type or None
    return File(
        content=response.content,
        mime_type=mime if mime in File.valid_mime_types() else None,
        format=_subtype(mime),
        filename=filename or PurePosixPath(urlsplit(url).path).name or None,
    )


async def _inbound_media(images: Sequence[InboundImage], files: Sequence[InboundFile] = ()) -> dict:
    """The agno `arun(**media)` kwargs for a turn's inbound attachments (drops any
    item that has neither usable bytes nor an http(s)/data URL)."""
    candidates = (_inbound_image(i.url, i.data_base64, i.mime_type) for i in images)
    built_images = await _public_images(img for img in candidates if img is not None)
    built_files: list[File] = []
    for i in files:
        file = await _inbound_file(i.url, i.data_base64, i.mime_type, i.filename)
        if file is not None:
            built_files.append(file)
    media: dict = {}
    if built_images:
        media["images"] = built_images
    if built_files:
        media["files"] = built_files
    return media


class FlushRequest(BaseModel):
    user_id: str = Field(min_length=1)


class FlushReply(BaseModel):
    dropped_turns: int


def _sse(event: str, data: dict) -> str:
    """One SSE frame: named event + single-line JSON payload."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _greeting_instruction(now: datetime | None = None, due_reminders: str = "") -> str:
    """The greeting turn's run input: the greet policy prompt (overlay-able per
    persona — prompts/greet.md) plus the local time of day, read per request so
    every greeting gets the real clock. Due reminders, when the deployment
    tracks them, ride along so the greeting is where a reminder actually
    fires — weave them in naturally, don't dump the list."""
    from magi.core.prompts import load_prompt

    stamp = (now or datetime.now()).strftime("%A %H:%M")
    parts = [load_prompt("greet.md"), f"Local time: {stamp}."]
    if due_reminders:
        parts.append(
            "Reminders now due for this user (mention them naturally in your greeting):\n"
            + due_reminders
        )
    return "\n\n".join(parts)


# --- OpenAI-compatible shim (so stock chat UIs work unchanged) ----------------
# The one model id this service advertises; OpenAI clients require a model to
# select, but the brain is fixed so the request's `model` is otherwise ignored.
_OPENAI_MODEL_ID = "chatbot"


class _ImageUrl(BaseModel):
    """The `image_url` payload of an OpenAI content part (a URL or `data:` URI)."""

    url: str
    detail: str | None = None


class _ContentPart(BaseModel):
    """One element of OpenAI's array-form message content (text or image)."""

    type: str
    text: str | None = None
    image_url: _ImageUrl | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list[_ContentPart] | None = None


class ChatCompletionRequest(BaseModel):
    """The slice of OpenAI's chat-completions body this shim honors."""

    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = None
    stream: bool = False
    user: str | None = None


def _message_text(content: str | list[_ContentPart] | None) -> str:
    """The plain text of a message, flattening OpenAI's array content form."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.text for p in content if p.type == "text" and p.text)
    return ""


def _message_images(content: str | list[_ContentPart] | None) -> list[Image]:
    """The inbound images of a message (OpenAI `image_url` parts → agno Images)."""
    if not isinstance(content, list):
        return []
    out: list[Image] = []
    for p in content:
        if p.type == "image_url" and p.image_url:
            img = _inbound_image(p.image_url.url, None, None)
            if img is not None:
                out.append(img)
    return out


def _last_user_turn(messages: Sequence[ChatMessage]) -> tuple[str, list[Image]]:
    """The latest user turn's text + images — the only message forwarded; memory
    carries the rest."""
    for msg in reversed(messages):
        if msg.role == "user":
            text = _message_text(msg.content).strip()
            images = _message_images(msg.content)
            if text or images:
                return text, images
    return "", []


def _derive_session_id(messages: Sequence[ChatMessage], user_id: str) -> str:
    """A stable session id for a stateless client: hash the chat's first user
    message (constant across the chat's turns) so the same chat maps to the same
    server-side session. Distinct chats opening identically collide — pass
    `X-Session-Id` for an exact mapping."""
    for msg in messages:
        if msg.role == "user":
            seed = _message_text(msg.content)
            if seed:
                digest = hashlib.sha1(f"{user_id}:{seed}".encode()).hexdigest()
                return f"oai-{digest[:16]}"
    return "oai-default"


def _media_markdown(media: Sequence[MediaItem]) -> str:
    """Reply media folded into chat text: images inline, everything else linked.
    Empty string when there's nothing to append."""
    lines: list[str] = []
    for m in media:
        if m.url:
            src = m.url
        elif m.data_base64:
            src = f"data:{m.mime_type or 'application/octet-stream'};base64,{m.data_base64}"
        else:
            continue
        label = m.filename or m.kind
        lines.append(f"![{label}]({src})" if m.kind == "image" else f"[{label}]({src})")
    return ("\n\n" + "\n".join(lines)) if lines else ""


def _chat_chunk(
    completion_id: str,
    created: int,
    model: str,
    delta: dict,
    finish_reason: str | None = None,
) -> str:
    """One `chat.completion.chunk` SSE frame (OpenAI streams bare `data:` lines)."""
    payload = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class MCPConnection(Protocol):
    """The slice of an agno MCP toolkit this app drives over its lifespan: open
    the connection at startup, close it at shutdown."""

    async def connect(self) -> None: ...
    async def close(self) -> None: ...


def _mcp_lifespan(
    mcp_toolkits: Sequence[MCPConnection],
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """A FastAPI lifespan that opens each member's MCP connection at startup and
    closes it at shutdown, on the serving event loop.

    Pre-connecting (vs. letting agno connect per delegation) keeps the session
    warm, surfaces the server's tool names in the lead's roster, and fails loud
    at startup if the MCP server is misconfigured. Best-effort: a connect error
    is logged, not fatal — agno still retries on the member's next run, and a
    deployment with no MCP toolkit (the default direct-HTTP Seanime) gets a
    plain no-op.
    """

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        for tk in mcp_toolkits:
            try:
                await tk.connect()
                log_info(f"api: connected MCP toolkit {type(tk).__name__}")
            except Exception as exc:  # noqa: BLE001 - degrade, don't crash startup
                log_warning(f"api: MCP toolkit connect failed ({exc}); will retry per run")
        try:
            yield
        finally:
            for tk in mcp_toolkits:
                try:
                    await tk.close()
                except Exception as exc:  # noqa: BLE001 - shutdown is best-effort
                    log_warning(f"api: MCP toolkit close failed ({exc})")

    return lifespan


def create_app(
    conversation: ConversationService,
    auth_token: str | None = None,
    *,
    cors_origins: Sequence[str] | None = None,
    trusted_hosts: Sequence[str] = (),
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    mcp_toolkits: Sequence[MCPConnection] | None = None,
    admin_app: FastAPI | None = None,
    title_fn: TitleFn | None = None,
    voice: VoiceService | None = None,
) -> FastAPI:
    """The FastAPI app over an already-built `ConversationService` (pure factory).

    `cors_origins`: web origins allowed to call /v1 from a browser (empty/None =
    no CORS headers; "*" narrows to loopback origins when there is no token).
    `trusted_hosts`: public DNS names a tokenless app may be addressed by.
    `mcp_toolkits`: agno MCP toolkits to connect at startup and
    close at shutdown (empty/None = none) — see `_mcp_lifespan`. `admin_app`, when
    given, is mounted onto this same app (see `config.admin_enabled` / ADR 0002)
    so one process/port serves both the chat API and the admin surface. `title_fn`
    (magi/agent/title, injected by serve()) powers /v1/title; None = 503 there.
    `voice` (magi/core/voice) powers /v1/tts and /v1/stt; None = 503 there.
    """
    app = FastAPI(title="chatbot", version="1", lifespan=_mcp_lifespan(mcp_toolkits or ()))

    origins = list(cors_origins or ())
    app.add_middleware(BodyLimit, max_bytes=max_body_bytes)
    if auth_token is None:
        app.add_middleware(BrowserOriginGuard, trusted_hosts=trusted_hosts, allowed_origins=origins)
    if origins:
        # Added last so it wraps the guards and answers preflights itself. Auth is
        # a Bearer token, not a cookie, so credentials are not allowed.
        loopback_only = auth_token is None and "*" in origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[o for o in origins if o != "*"] if loopback_only else origins,
            allow_origin_regex=LOOPBACK_ORIGIN_REGEX if loopback_only else None,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    bearer = HTTPBearer(auto_error=False)

    def require_auth(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        if auth_token is None:
            return
        if credentials is None or not token_matches(credentials.credentials, auth_token):
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.post(
        "/v1/sessions/{session_id}/messages",
        response_model=MessageReply,
        dependencies=[Depends(require_auth)],
    )
    async def post_message(session_id: str, body: MessageRequest) -> MessageReply:
        reply = await conversation.handle(
            user_id=_scoped(body.user_id),
            session_id=session_id,
            text=body.text,
            media=await _inbound_media(body.images, body.files),
        )
        # Errors travel in-band (`is_error`), not as HTTP errors: the run finished
        # and produced an honest reply for the client to show — that's a 200.
        return _to_wire(reply)

    def _stream_response(
        items: AsyncIterator[ConversationStreamEvent | ConversationReply],
    ) -> StreamingResponse:
        """Map a conversation event stream onto the SSE wire (shared by the
        message and greeting stream routes)."""

        async def events() -> AsyncIterator[str]:
            async for item in items:
                # Live observability frames (thinking + tool activity) ride
                # alongside the text `delta`s; the terminal `done` frame stays
                # authoritative — clients render it over the assembled deltas.
                if isinstance(item, ConversationDelta):
                    yield _sse("delta", {"text": item.text})
                elif isinstance(item, ConversationMood):
                    # Arrives before the first delta (the mood pass runs pre-reply)
                    # so the client can react as the answer starts streaming.
                    yield _sse(
                        "meta",
                        {"mood": item.mood, "vocab_version": config.mood_vocab_version},
                    )
                elif isinstance(item, ConversationReasoning):
                    yield _sse("reasoning", {"text": item.text})
                elif isinstance(item, ConversationToolCall):
                    yield _sse(
                        "tool_call",
                        {"id": item.call_id, "name": item.name, "args": item.args},
                    )
                elif isinstance(item, ConversationToolResult):
                    yield _sse(
                        "tool_result",
                        {"id": item.call_id, "result": item.result, "is_error": item.is_error},
                    )
                else:
                    yield _sse("done", _to_wire(item).model_dump())

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            # SSE responses must never be buffered or cached along the way.
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post(
        "/v1/sessions/{session_id}/messages/stream",
        dependencies=[Depends(require_auth)],
    )
    async def post_message_stream(session_id: str, body: MessageRequest) -> StreamingResponse:
        media = await _inbound_media(body.images, body.files)
        return _stream_response(
            conversation.handle_stream(
                user_id=_scoped(body.user_id), session_id=session_id, text=body.text, media=media
            )
        )

    @app.post(
        "/v1/sessions/{session_id}/greet",
        dependencies=[Depends(require_auth)],
    )
    async def post_greet_stream(session_id: str, body: GreetRequest) -> StreamingResponse:
        """An assistant-initiated turn: the assistant opens the conversation.

        Streams with the same SSE framing as a message turn (mood frame
        included). No user message is recorded — session history gains only the
        greeting. The greeting policy is prompts/greet.md (overlay-able per
        persona), given the local time of day."""
        due = ""
        if config.reminders_enabled:
            from magi.agent.tools.reminders import due_reminders_text

            try:
                due = due_reminders_text(conversation.memory.store.root, _scoped(body.user_id))
            except Exception:  # noqa: BLE001 — reminders must never break a greeting.
                due = ""
        return _stream_response(
            conversation.greet_stream(
                user_id=_scoped(body.user_id),
                session_id=session_id,
                instruction=_greeting_instruction(due_reminders=due),
            )
        )

    @app.post(
        "/v1/sessions/{session_id}/flush",
        response_model=FlushReply,
        dependencies=[Depends(require_auth)],
    )
    def post_flush(session_id: str, body: FlushRequest) -> FlushReply:
        return FlushReply(dropped_turns=conversation.flush(_scoped(body.user_id), session_id))

    @app.get("/v1/sessions/{session_id}/context", dependencies=[Depends(require_auth)])
    def get_context(session_id: str, user_id: str = Query(min_length=1)) -> dict:
        return conversation.context_stats(_scoped(user_id), session_id)

    # --- session archive (previous-chat reference) ------------------------
    @app.get("/v1/sessions", response_model=SessionsOut, dependencies=[Depends(require_auth)])
    def list_sessions(user_id: str = Query(min_length=1)) -> SessionsOut:
        """The server-side session archive for one user, newest activity first.
        The web client keeps its own registry (titles, pins); this is the
        engine's truth about what was actually said."""
        overview = conversation.memory.store.session_overview(_scoped(user_id))
        return SessionsOut(sessions=[SessionInfo(**s) for s in overview])

    @app.get(
        "/v1/sessions/search",
        response_model=HistorySearchOut,
        dependencies=[Depends(require_auth)],
    )
    def search_sessions(
        q: str = Query(min_length=1),
        user_id: str = Query(min_length=1),
        limit: int = Query(default=8, ge=1, le=50),
    ) -> HistorySearchOut:
        """Search one user's past conversations server-side — transcripts,
        session summaries, and episodes. Backs "reference a previous chat"."""
        hits = conversation.memory.store.search_history(_scoped(user_id), q, limit)
        return HistorySearchOut(hits=[HistoryHit(**h) for h in hits])

    @app.get(
        "/v1/sessions/{session_id}/transcript",
        response_model=TranscriptOut,
        dependencies=[Depends(require_auth)],
    )
    def get_transcript(session_id: str, user_id: str = Query(min_length=1)) -> TranscriptOut:
        """One stored session's turns + rolling summary (the capped live window
        — older turns live on only in the summary/episodes)."""
        from magi.core.memory.kinds import strip_header

        mem = conversation.memory.store.scoped(_scoped(user_id), session_id)
        summary = strip_header(mem.session_summary.read())
        return TranscriptOut(
            turns=[
                TranscriptTurn(
                    role=str(t.get("role", "?")),
                    content=str(t.get("content", "")),
                    ts=ts if isinstance(ts := t.get("ts"), str) else None,
                )
                for t in mem.live_turns.read()
            ],
            summary=summary or None,
        )

    @app.post(
        "/v1/title",
        response_model=TitleOut,
        dependencies=[Depends(require_auth)],
    )
    async def post_title(body: TitleRequest) -> TitleOut:
        """A short model-made title for a conversation's opening exchange —
        labeling only, nothing recorded. 503 when this deployment wired no title
        pass; a null title means the pass produced nothing usable and the client
        should keep its own derived title."""
        if title_fn is None:
            raise HTTPException(status_code=503, detail="no title pass wired")
        return TitleOut(title=await title_fn(body.text))

    @app.post("/v1/tts", dependencies=[Depends(require_auth)])
    async def post_tts(body: TtsRequest) -> Response:
        """Speak `text` through the TTS sidecar; the raw audio comes back with
        its real mime type. `mood` shapes delivery (tts_mood_styles). 503 when
        no TTS is wired — clients degrade to silent text."""
        if voice is None or not voice.tts_enabled:
            raise HTTPException(status_code=503, detail="no tts sidecar wired")
        try:
            audio, mime = await voice.synthesize(body.text, mood=body.mood)
        except VoiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except VoiceUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(content=audio, media_type=mime, headers={"Cache-Control": "no-store"})

    @app.post(
        "/v1/stt",
        response_model=TranscriptionOut,
        dependencies=[Depends(require_auth)],
    )
    async def post_stt(file: UploadFile = FormFile(...)) -> TranscriptionOut:
        """Transcribe recorded speech (multipart `file`) via the STT sidecar.
        503 when no STT is wired — clients keep their browser-side dictation
        fallback or hide the mic."""
        if voice is None or not voice.stt_enabled:
            raise HTTPException(status_code=503, detail="no stt sidecar wired")
        data = await file.read()
        if not data:
            raise HTTPException(status_code=400, detail="empty audio upload")
        try:
            result = await voice.transcribe(
                data,
                filename=file.filename or "audio.webm",
                mime=file.content_type or "audio/webm",
            )
        except VoiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except VoiceUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return TranscriptionOut(
            text=result.text, language=result.language, duration=result.duration
        )

    @app.get("/v1/reminders", dependencies=[Depends(require_auth)])
    def get_reminders(user_id: str = Query(min_length=1)) -> dict:
        """The user's reminders (for a client panel). Empty list when the
        feature is off — clients need no separate capability probe."""
        if not config.reminders_enabled:
            return {"reminders": []}
        from magi.agent.tools.reminders import read_reminders

        items = read_reminders(conversation.memory.store.root, _scoped(user_id))
        return {"reminders": items}

    @app.get(
        "/v1/memory/facts",
        response_model=SelfMemoryOut,
        dependencies=[Depends(require_auth)],
    )
    def get_memory_facts(user_id: str = Query(min_length=1)) -> SelfMemoryOut:
        """The durable facts the assistant keeps about this user — read-only, for
        the companion's ambient memory panel. Same trust model as chat: the
        bearer stays in the BFF, which supplies the (pinned) user id; edits stay
        on the admin surface. A session id is irrelevant — facts are user-level."""
        mem = conversation.memory.store.scoped(_scoped(user_id), "_self")
        return SelfMemoryOut(
            facts=[
                MemoryFact(text=str(f.get("text", "")), ts=str(f.get("ts", "")))
                for f in mem.long_term_facts.read()
                if str(f.get("text", "")).strip()
            ]
        )

    @app.get(
        "/v1/introspection",
        response_model=TeamSnapshot,
        dependencies=[Depends(require_auth)],
    )
    def get_introspection() -> TeamSnapshot:
        """A read-only snapshot of the live roster: lead model, members (role/model/
        tools), team-level tools, and MCP servers with their connection status. For
        an operator UI to see exactly what this process runs — it reads the assembled
        runner, never the model."""
        return build_snapshot(getattr(conversation, "runner", None))

    # --- bot identity (read-only; managed via the admin surface) ----------
    @app.get(
        "/v1/identity",
        response_model=IdentityOut,
        dependencies=[Depends(require_auth)],
    )
    def get_identity() -> IdentityOut:
        """The bot's presented identity (name, description, whether a picture is
        set). The chat UI renders this as the assistant's face + name; edits go
        through the admin surface, not here."""
        store = conversation.memory.store.identity
        ident = store.read()
        return IdentityOut(
            display_name=ident.display_name,
            description=ident.description,
            has_avatar=ident.has_avatar,
            avatar_mime=ident.avatar_mime,
            version=store.version(),
            # The mood vocabulary rides the identity payload so one fetch tells a
            # client both who the bot is and which moods it may stream.
            moods=list(config.mood_vocabulary) if config.mood_enabled else [],
            mood_vocab_version=config.mood_vocab_version,
            expressions={
                mood: ExpressionOut(mime=entry["mime"], version=entry["version"])
                for mood, entry in store.expressions().items()
            },
            tts_enabled=voice is not None and voice.tts_enabled,
            stt_enabled=voice is not None and voice.stt_enabled,
        )

    @app.get("/v1/identity/avatar", dependencies=[Depends(require_auth)])
    def get_identity_avatar(mood: str | None = Query(default=None)) -> Response:
        """The bot's profile-picture bytes (404 when none is set).

        With `?mood=…` this serves that mood's expression portrait instead
        (`neutral` is the avatar itself); 404 when the pack has no such portrait —
        the client falls back to its bundled art."""
        store = conversation.memory.store.identity
        if mood is None:
            got = store.avatar_bytes()
        else:
            try:
                got = store.expression_bytes(mood)
            except ValueError as exc:  # a malformed mood key, not a missing portrait
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        if got is None:
            raise HTTPException(status_code=404, detail="no such portrait")
        data, mime = got
        # Content changes in place on edit, so don't let a cache pin the old one;
        # the UI busts by version query anyway.
        return Response(content=data, media_type=mime, headers={"Cache-Control": "no-cache"})

    # --- OpenAI-compatible shim -------------------------------------------
    @app.get("/v1/models", dependencies=[Depends(require_auth)])
    def list_models() -> dict:
        """The one model this service advertises — lets UIs auto-discover it."""
        return {
            "object": "list",
            "data": [
                {
                    "id": _OPENAI_MODEL_ID,
                    "object": "model",
                    "created": int(time.time()),
                    "owned_by": "chatbot",
                }
            ],
        }

    @app.post(
        "/v1/chat/completions",
        response_model=None,
        dependencies=[Depends(require_auth)],
    )
    async def chat_completions(
        body: ChatCompletionRequest,
        x_session_id: str | None = Header(default=None),
        x_user_id: str | None = Header(default=None),
    ) -> dict | StreamingResponse:
        text, references = _last_user_turn(body.messages)
        images = await _public_images(references)
        if not text and not images:
            raise HTTPException(
                status_code=400, detail="no user message with text or image content"
            )
        user_id = x_user_id or body.user or "openai"
        session_id = x_session_id or _derive_session_id(body.messages, user_id)
        user_id = _scoped(user_id)
        media = {"images": images} if images else {}
        model = body.model or _OPENAI_MODEL_ID
        created = int(time.time())
        completion_id = f"chatcmpl-{uuid.uuid4().hex}"

        if not body.stream:
            wire = _to_wire(
                await conversation.handle(
                    user_id=user_id, session_id=session_id, text=text, media=media
                )
            )
            message: dict = {
                "role": "assistant",
                "content": wire.text + _media_markdown(wire.media),
            }
            if wire.reasoning:
                message["reasoning_content"] = wire.reasoning
            return {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }

        async def events() -> AsyncIterator[str]:
            # Lead frame announces the assistant role (OpenAI convention).
            yield _chat_chunk(completion_id, created, model, {"role": "assistant"})
            streamed_any = False
            final: ConversationReply | None = None
            async for item in conversation.handle_stream(
                user_id=user_id, session_id=session_id, text=text, media=media
            ):
                if isinstance(item, ConversationDelta):
                    if item.text:
                        streamed_any = True
                        yield _chat_chunk(completion_id, created, model, {"content": item.text})
                else:
                    final = item
            # Trailing content: the full text only if nothing streamed (error /
            # non-delta path), plus any media that has no slot in the wire format.
            if final is not None:
                wire = _to_wire(final)
                tail = (wire.text if not streamed_any else "") + _media_markdown(wire.media)
                if tail:
                    yield _chat_chunk(completion_id, created, model, {"content": tail})
            yield _chat_chunk(completion_id, created, model, {}, finish_reason="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    if admin_app is not None:
        # Mounted at "/" LAST so it only catches what the routes above don't —
        # i.e. everything under /admin/... — the same fallback-mount pattern used
        # to serve an SPA behind an API. One process, one port; admin_host/
        # admin_port are unused in this mode (see config.admin_enabled).
        app.mount("/", admin_app)

    return app


def _collect_mcp_toolkits(runner: object) -> list[MCPConnection]:
    """The MCP toolkits hanging off a team's members, so the app can manage their
    connection lifecycle (see `_mcp_lifespan`). Duck-typed and defensive: a plain
    Agent runner, or members with no MCP tools, yields an empty list."""
    from magi.agent.tools.seanime_mcp import is_mcp_toolkit

    toolkits: list[MCPConnection] = []
    for member in getattr(runner, "members", []) or []:
        for tool in getattr(member, "tools", []) or []:
            if is_mcp_toolkit(tool):
                toolkits.append(tool)
    return toolkits


def build_api_conversation(db: BaseDb | None = None) -> ConversationService:
    """The chat stack this channel serves when it runs on its own."""
    from magi.agent.members import MEMBER_BUILDERS, build_discord_agent
    from magi.channels.bootstrap import build_conversation_service
    from magi.core.prompts import load_prompt

    log_info(f"building api conversation (db={'injected' if db else 'default'})")
    return build_conversation_service(
        channel_guidance=load_prompt("channels/api.md"),
        db=db,
        # The Discord specialist needs a live Discord conversation context; over
        # the API there is none, so it's left off the roster.
        member_builders=[b for b in MEMBER_BUILDERS if b is not build_discord_agent],
    )


def build_api_app_for(conversation: ConversationService) -> FastAPI:
    """The HTTP app over an already-built conversation (the gateway's shared
    brain, or this channel's own). Applies the API's output guidance, and
    mounts the admin surface when `config.admin_enabled`."""
    from magi.core.config import config
    from magi.core.prompts import load_prompt

    conversation = conversation.with_guidance(load_prompt("channels/api.md"))
    if config.api_auth_token is None:
        log_info("api: auth DISABLED (API_AUTH_TOKEN not set) — keep the bind local")
    if config.api_cors_origins:
        log_info(f"api: CORS enabled for origins {config.api_cors_origins}")

    admin_app = None
    if config.admin_enabled:
        from magi.channels.admin import build_admin_app

        log_info(
            "api: admin surface ALSO mounted on this app, under /admin/v1/* (config.admin_enabled)"
        )
        # Hand the admin app the same memory orchestrator this app's chat path uses,
        # so its operator triggers (summarize / curate / flush) run the real
        # model-backed passes instead of 503-ing.
        admin_app = build_admin_app(memory_manager=conversation.memory)

    # The auto-title pass (one cheap member-model call per new conversation).
    from magi.agent.title import build_title_pass
    from magi.core.voice import build_voice_service

    return create_app(
        conversation,
        auth_token=config.api_auth_token,
        cors_origins=config.api_cors_origins,
        trusted_hosts=config.api_trusted_hosts,
        max_body_bytes=config.api_max_body_bytes,
        # Seanime-over-MCP is the only MCP member today; connect it at startup.
        mcp_toolkits=_collect_mcp_toolkits(conversation.runner),
        admin_app=admin_app,
        title_fn=build_title_pass(),
        # The voice sidecars (tts/stt), when this deployment wired any.
        voice=build_voice_service(),
    )


def build_api_app(db: BaseDb | None = None) -> FastAPI:
    """Composition root: the real stack from config, served over HTTP."""
    return build_api_app_for(build_api_conversation(db))


class ApiAdapter:
    """This channel as a `gateway.PlatformAdapter` (ADR 0003) — how the HTTP
    API runs through `gateway.run_gateway` alongside other adapters in one
    process (`channels/registry.py`, ADR 0005).
    """

    platform: str = _PLATFORM

    def __init__(self, app: FastAPI, host: str, port: int) -> None:
        import uvicorn

        self._server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))

    def request_stop(self) -> None:
        """Let uvicorn finish in-flight requests and its lifespan (gateway.Stoppable)."""
        self._server.should_exit = True

    async def serve_async(self) -> None:
        await self._server.serve()


def build_api_adapter(db: BaseDb | None = None) -> ApiAdapter:
    """Composition root for the `PlatformAdapter` form — wraps `build_api_app`,
    it does not reimplement it, so the two stay in lockstep."""
    from magi.core.config import config

    return ApiAdapter(build_api_app(db), host=config.api_host, port=config.api_port)
