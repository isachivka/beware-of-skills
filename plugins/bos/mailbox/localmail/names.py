"""Session names, slugs and short codes."""
import hashlib
import re
from typing import Optional, Set

MAX_NAME = 64
MAX_SLUG = 32
MIN_CODE = 5
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"

_NAME_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)
_BAD_RE = re.compile(r"[^\w.\-]+|_+", re.UNICODE)
_SLUG_BAD_RE = re.compile(r"[\W_]+", re.UNICODE)


def provisional_name(cwd: str, branch: Optional[str]) -> str:
    base = cwd.rstrip("/").rsplit("/", 1)[-1]
    raw = base + ("-" + branch if branch else "")
    name = _BAD_RE.sub("-", raw).strip("-.")
    name = re.sub(r"-{2,}", "-", name)[:MAX_NAME].strip("-.")
    return name or "session"


def slug(title: str) -> str:
    s = _SLUG_BAD_RE.sub("-", title.lower()).strip("-")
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
    if not _NAME_RE.match(name):
        return "name may contain only letters, digits, '-', '_' and '.' (no spaces or '@')"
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
