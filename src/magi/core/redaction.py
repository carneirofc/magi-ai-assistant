"""Keeping credentials out of logs and config listings.

`redact` walks a value about to be shown and masks what looks like a credential:
values under sensitive names, everything in a `headers` / `env` section, and
credentials written inside text (URL userinfo, query strings, JSON, bearer
headers). It is for display only; never feed its result back into the app.
"""

import re
from typing import Final

from pydantic import BaseModel, TypeAdapter

MASK: Final = "***"

_SENSITIVE_NAME: Final = re.compile(
    r"[\w-]*(?:api[_-]?key|access[_-]?key|secret|password|passwd|credential|signature)[\w-]*"
    r"|(?:[\w-]*[_-])?(?:auth|token|cookie|authorization)|key|sig|pwd",
    re.IGNORECASE,
)
_ENV_STYLE_SECTIONS: Final = frozenset({"headers", "env"})
_MAPPING: Final = TypeAdapter(dict[object, object])
_SEQUENCE: Final = TypeAdapter(list[object])
_URL_USERINFO: Final = re.compile(r"(\b[a-z][a-z0-9+.-]{0,20}://)[^\s/@?#]+@", re.IGNORECASE)
_AUTH_SCHEME: Final = re.compile(r"(\b(?:[Bb]earer|Basic)\s+)[\w.~+/=-]{8,}")
# The name is matched whole and judged in code, so long runs stay linear.
_QUOTED_PAIR: Final = re.compile(r"""(?<![\w-])([\w-]{1,64})(\\?["']\s*:\s*\\?["'])([^"'\\]+)""")
_ASSIGNED_PAIR: Final = re.compile(r"""(?<![\w-])([\w-]{1,64})(=)([^&\s"'#]+)""")


def _mask_pair(match: re.Match[str]) -> str:
    name, separator, _ = match.groups()
    return f"{name}{separator}{MASK}" if _SENSITIVE_NAME.fullmatch(name) else match[0]


def redact_text(text: str) -> str:
    text = _URL_USERINFO.sub(rf"\1{MASK}@", text)
    text = _AUTH_SCHEME.sub(rf"\1{MASK}", text)
    text = _QUOTED_PAIR.sub(_mask_pair, text)
    return _ASSIGNED_PAIR.sub(_mask_pair, text)


def redact(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, BaseModel):
        return redact(value.model_dump(mode="json"))
    if isinstance(value, dict):
        entries = _MAPPING.validate_python(value)
        return {name: redact_entry(str(name), item) for name, item in entries.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in _SEQUENCE.validate_python(value)]
    return value


def redact_entry(name: str, item: object) -> object:
    if item is None or item == "":
        return item
    if name.lower() in _ENV_STYLE_SECTIONS and isinstance(item, dict):
        return dict.fromkeys(_MAPPING.validate_python(item), MASK)
    if _SENSITIVE_NAME.fullmatch(name) and not isinstance(item, (bool, int, float)):
        return MASK
    return redact(item)
