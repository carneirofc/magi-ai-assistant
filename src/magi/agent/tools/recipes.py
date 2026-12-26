"""Recipe tools — operator-approved declarative HTTP tools, loaded at startup.

The other half of the evolution loop (magi/core/evolution.py): an approved
`tool` proposal lands as `<memory_dir>/tools-runtime/<name>.json`, and this
loader turns each recipe into a real callable tool at team build. Recipes are
data, not code — method + url_template (+ `{param}` placeholders, query
params, static headers) — so the assistant's capability can grow without
arbitrary code execution ever entering the pipeline.

Execution is deliberately plain: substitute the declared params, make the one
HTTP call, return the (capped) response text. The operator approved the
recipe, so the host written in its template is trusted, private or not. That
trust covers nothing else: values are percent-encoded so they cannot leave
their slot, a host built from a parameter must be public, and a redirect to
another origin loses the recipe's headers (`magi/core/safe_fetch.py`).
"""

import re
from pathlib import Path
from typing import Annotated, Final
from urllib.parse import quote

import httpx
from agno.tools import tool
from agno.tools.function import Function
from agno.utils.log import log_info, log_warning
from pydantic import BaseModel, Field

from magi.agent.tools.outputs import ToolOutput, fail, ok
from magi.core.evolution import ProposalError, validate_recipe
from magi.core.safe_fetch import ResponseTooLargeError, fetch, origin_of

_TIMEOUT_S: Final[float] = 30.0
_MAX_BODY_CHARS: Final[int] = 20_000
_MAX_BODY_BYTES: Final[int] = 2 * 1024 * 1024
_PLACEHOLDER: Final = re.compile(r"\{(\w+)\}")
_AUTHORITY: Final = re.compile(r"^[a-z]+://[^/?#]*", re.IGNORECASE)


class RecipeCallData(BaseModel):
    tool: str = Field(description="Which recipe tool ran.")
    url: str = Field(description="The URL that was called (after substitution).")
    status: int = Field(description="HTTP status code.")
    body: str = Field(description="Response text (truncation marked).")


def fill_template(template: str, params: dict[str, str]) -> tuple[str, dict[str, str]]:
    """The URL with every placeholder filled, and the params left for the query.
    Raises ValueError on a missing value or one that would change the path."""
    names = set(_PLACEHOLDER.findall(template))
    if missing := sorted(names - params.keys()):
        raise ValueError(f"missing value(s) for {', '.join(missing)}")
    if any(params[name] in (".", "..") for name in names):
        raise ValueError("a path value cannot be '.' or '..'")
    url = _PLACEHOLDER.sub(lambda m: quote(params[m[1]], safe=""), template)
    return url, {k: v for k, v in params.items() if k not in names}


def _vouched_origins(template: str) -> set[str]:
    authority = _AUTHORITY.match(template)
    if authority is None or "{" in authority[0]:
        return set()
    return {origin_of(authority[0])}


def _build_one(recipe: dict) -> Function:
    name = str(recipe["name"])
    method = str(recipe["method"]).upper()
    url_template = str(recipe["url_template"])
    param_desc: dict = recipe.get("params") or {}
    headers: dict = recipe.get("headers") or {}

    vouched_origins = _vouched_origins(url_template)

    param_hint = (
        " Parameters: " + "; ".join(f"{k} — {v}" for k, v in param_desc.items())
        if param_desc
        else ""
    )

    @tool(
        name=name,
        description=str(recipe["description"]),
        instructions=(
            f"Operator-approved HTTP recipe: {method} {url_template}."
            f"{param_hint} Pass `params` as a JSON object; names matching a "
            "`{placeholder}` substitute into the URL, the rest ride as query "
            "parameters. Validate the response before relaying it."
        ),
        show_result=True,
    )
    async def recipe_tool(
        params: Annotated[
            dict[str, str],
            Field(default_factory=dict, description="Parameter values (name -> value)."),
        ] = {},  # noqa: B006 — agno reads the annotation default; never mutated.
    ) -> ToolOutput[RecipeCallData]:
        """Run this approved HTTP recipe with the given parameters."""
        try:
            url, query = fill_template(url_template, params or {})
        except ValueError as exc:
            return fail(f"{name}: {exc}.")
        try:
            resp = await fetch(
                url,
                method=method,
                params=query or None,
                headers=headers,
                max_bytes=_MAX_BODY_BYTES,
                timeout_s=_TIMEOUT_S,
                vouched_origins=vouched_origins,
            )
        except ResponseTooLargeError as exc:
            return fail(f"{name}: the response is over {exc.limit} bytes.")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return fail(f"{name}: request failed ({type(exc).__name__}: {exc}).")
        body = resp.text
        if len(body) > _MAX_BODY_CHARS:
            body = body[:_MAX_BODY_CHARS] + f"\n…[truncated {len(body) - _MAX_BODY_CHARS}+ chars]"
        return ok(
            f"{name}: {resp.status_code}.",
            RecipeCallData(
                tool=name, url=str(resp.request.url), status=resp.status_code, body=body
            ),
        )

    return recipe_tool


def build_recipe_tools(memory_root: Path) -> list:
    """Every approved recipe under `<memory_root>/tools-runtime`, as tools.
    Invalid files are skipped with a warning — one bad recipe must not cost
    the rest (or the boot)."""
    runtime = Path(memory_root) / "tools-runtime"
    if not runtime.is_dir():
        return []
    tools = []
    for path in sorted(runtime.glob("*.json")):
        try:
            recipe = validate_recipe(path.read_text(encoding="utf-8"))
        except (ProposalError, OSError) as exc:
            log_warning(f"recipes: skipping {path.name}: {exc}")
            continue
        tools.append(_build_one(recipe))
        log_info(f"recipes: tool '{recipe['name']}' loaded from {path.name}")
    return tools


def _parse_recipe_file(path: Path) -> dict:
    """Test seam: parse+validate one recipe file (raises on invalid)."""
    return validate_recipe(path.read_text(encoding="utf-8"))
