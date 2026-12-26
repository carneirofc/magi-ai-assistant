"""Vision tools: pull a remote image into the model's own context.

The model is multimodal but only ever *sees* media the host hands it via
`arun(images=...)` — i.e. Discord attachments. When a user instead pastes an
image *link* in their message text, nothing fetches it, so the model is left
guessing about pixels it never received (and tends to hallucinate a plausible
description).

`view_image_from_url` closes that gap: the model calls it with a URL, we
download the bytes here, and return them as a `ToolResult` image. agno then
appends a follow-up user message carrying that image, so the bytes land in the
model's context for its next step — it actually looks instead of guessing.
"""

from typing import Annotated

import httpx
from agno.media import Image
from agno.tools import tool
from agno.tools.function import ToolResult
from agno.utils.log import log_info, log_warning
from pydantic import Field

from magi.core.media import is_media_url_allowed, view_only_id
from magi.core.redaction import redact_text
from magi.core.safe_fetch import ResponseTooLargeError, fetch

# Don't pull a whole movie into context because a link happened to resolve to
# one. 20 MB comfortably covers any real image; bigger almost certainly isn't one.
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_FETCH_TIMEOUT_S = 20.0
# A browser-ish UA: some CDNs (Discord's included) 403 the default httpx agent.
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AlyssaBot/1.0; +https://discord.com)"}


@tool(
    description="Download a direct image URL into the model context for visual inspection.",
    instructions=(
        "An image attached to this turn is ALREADY in your context — look at it directly; do not call this tool "
        "for it. Use this ONLY for a direct HTTP(S) image link the user typed in their message or that a source "
        "tool returned this turn — never invent, guess, reconstruct, or re-fetch a URL. "
        "This is view-only and not delivered to the user; use send_media_from_url to attach media in the final reply."
    ),
    show_result=True,
)
async def view_image_from_url(
    url: Annotated[
        str,
        Field(
            min_length=8,
            description="Direct HTTP(S) URL that returns image bytes.",
        ),
    ],
) -> ToolResult:
    """Download an image from a URL so you can actually see and reason about it.

    An image already attached to this turn is in your context — just look at it
    and describe it; do NOT call this tool for it, and never invent or reconstruct
    a URL to "re-fetch" it. There is no upload service in this stack.

    Use this only when the user shares a direct link to an image (a URL ending in
    .png/.jpg/.jpeg/.gif/.webp, or a CDN/attachment link that serves an image)
    and wants you to look at it. The image is loaded into your context, so after
    calling this you can describe its real contents instead of guessing.

    Only pass a URL the user actually supplied (typed in their message) or one a
    source tool returned this turn. Never invent, guess, or reconstruct a URL.

    This fetches the bytes at the URL directly; it does not scrape web pages. If
    the user gives a link to a page (not the image itself), find the direct image
    URL first. Returns an error string if the URL isn't reachable or isn't an image.

    This is for YOU to look — the image is not sent to the user. To deliver an
    image (or any file) to the user as a real attachment, use
    `send_media_from_url` instead.
    """
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return ToolResult(content=f"Refusing to fetch non-http(s) URL: {url!r}")
    if not is_media_url_allowed(url):
        log_warning(f"view_image_from_url: refusing unsourced URL {redact_text(url)}")
        return ToolResult(
            content=(
                "Refusing to fetch an unsourced image URL — do not invent, guess, or "
                "reconstruct one. Any image the user attached this turn is already in your "
                "context; look at it directly. Only pass a URL the user typed in their message "
                "or one a source tool returned this turn."
            )
        )

    try:
        resp = await fetch(
            url, max_bytes=_MAX_IMAGE_BYTES, timeout_s=_FETCH_TIMEOUT_S, headers=_HEADERS
        )
        resp.raise_for_status()
    except ResponseTooLargeError as exc:
        return ToolResult(content=f"Image is too large to view (limit {exc.limit} bytes).")
    except httpx.HTTPStatusError as exc:
        log_warning(f"view_image_from_url: HTTP {exc.response.status_code} for {redact_text(url)}")
        return ToolResult(
            content=f"Could not fetch image: HTTP {exc.response.status_code} for {url}"
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        log_warning(f"view_image_from_url: fetch failed for {redact_text(url)}: {exc}")
        return ToolResult(content=f"Could not fetch image from {url}: {exc}")

    ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if not ctype.startswith("image/"):
        return ToolResult(
            content=(
                f"The URL did not return an image (content-type: {ctype or 'unknown'}). "
                "If this is a web page, find the direct image URL and try again."
            )
        )

    data = resp.content

    # "image/png" -> "png"; drop any "image/svg+xml" style suffix to the base name.
    subtype = ctype.split("/", 1)[1] or None
    log_info(f"view_image_from_url: fetched {len(data)} bytes ({ctype}) from {redact_text(url)}")
    return ToolResult(
        content=f"Loaded the image from {url} ({ctype}, {len(data)} bytes). It is now visible to you.",
        # view-only id: this image is model input, not a deliverable — reply
        # media collection (magi/core/media.py) must not repost it to the user.
        images=[Image(id=view_only_id(), content=data, mime_type=ctype, format=subtype)],
    )


VISION_TOOLS = [view_image_from_url]
