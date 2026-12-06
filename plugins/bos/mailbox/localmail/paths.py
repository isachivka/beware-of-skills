"""State folder and small file helpers."""
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def state_dir() -> Path:
    env = os.environ.get("MAILBOX_HOME")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "mailbox"


def atomic_write(path: Path, data: bytes, fsync: bool = False) -> None:
    """Write data to path with mode 0600 via temp file + rename."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: Any) -> Any:
    """Parsed JSON from path, or default if missing or unreadable."""
    try:
        with open(str(path), "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError):
        return default
