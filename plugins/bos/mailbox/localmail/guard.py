"""Guard of the TCP listener (Claude module routes) and its token."""
import hmac
import os
import re
import secrets
from pathlib import Path
from typing import Mapping, Optional, Tuple

from . import paths

_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def check(headers: Mapping[str, str], port: int, token: str) -> Optional[Tuple[int, str]]:
    """None if the request may pass, else (status, error). Order: Host, Origin, token."""
    host = headers.get("Host")
    if host not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
        return 403, "forbidden host"
    if headers.get("Origin") is not None:
        return 403, "cross-origin requests are not allowed"
    auth = headers.get("Authorization") or ""
    given = auth[7:] if auth.startswith("Bearer ") else ""
    if not hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
        return 401, "missing or wrong token"
    return None


def load_or_create_token(state_dir: Path) -> str:
    """The token in state_dir/token (32 random bytes, hex); created once and reused."""
    p = Path(state_dir) / "token"
    try:
        t = p.read_text().strip()
    except OSError:
        t = ""
    if _TOKEN_RE.match(t):
        os.chmod(str(p), 0o600)
        return t
    t = secrets.token_hex(32)
    paths.atomic_write(p, (t + "\n").encode("ascii"))
    return t
