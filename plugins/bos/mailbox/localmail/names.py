"""Session names, slugs and short codes."""
import hashlib
import re
import unicodedata
from typing import Optional, Set

MAX_NAME = 64
MAX_SLUG = 32
MIN_CODE = 5
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"

_FORBIDDEN = "@:/"


def _bad_char(ch: str) -> bool:
    return ch in _FORBIDDEN or ch.isspace() or unicodedata.category(ch) == "Cc"


def provisional_name(cwd: str, branch: Optional[str]) -> str:
    base = cwd.rstrip("/").rsplit("/", 1)[-1]
    raw = base + ("-" + branch if branch else "")
    name = "".join("-" if _bad_char(c) else c for c in raw)[:MAX_NAME]
    return name or "session"


def slug(title: str) -> str:
    keep = "".join(
        c if unicodedata.category(c)[0] in "LNM" else "-" for c in title.lower()
    )
    s = re.sub(r"-{2,}", "-", keep).strip("-")
    if len(s) > MAX_SLUG:
        cut = s[:MAX_SLUG]
        i = cut.rfind("-")
        if i >= MAX_SLUG // 2:
            cut = cut[:i]
        s = cut.strip("-")
    return s


def check_name(name: str) -> Optional[str]:
    if not name:
        return "name is empty"
    if len(name) > MAX_NAME:
        return "name is longer than %d characters" % MAX_NAME
    if any(_bad_char(c) for c in name):
        return "name must not contain whitespace, control characters, '@', ':' or '/'"
    return None


def _b32(digest: bytes) -> str:
    n = int.from_bytes(digest, "big")
    out = []
    for _ in range(len(digest) * 8 // 5):
        out.append(CROCKFORD[n & 31])
        n >>= 5
    return "".join(reversed(out))


def short_code(session_id: str, taken: Set[str]) -> str:
    full = _b32(hashlib.sha256(session_id.lower().encode("utf-8")).digest())
    n = MIN_CODE
    while n < len(full) and full[:n] in taken:
        n += 1
    return full[:n]
