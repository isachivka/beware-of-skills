"""Same-machine local mailbox between agent sessions (Python 3.9 stdlib only)."""
from pathlib import Path


def _read_version() -> str:
    """plugins/bos/mailbox/VERSION: the one version of the package, the Claude module reads it too."""
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


VERSION = _read_version()
PROTOCOL = 1
MIN_PROTOCOL = 1


def version_tuple(v) -> tuple:
    """(major, minor, patch) of a semver string (pre-release/build ignored); () if it is not one."""
    if not isinstance(v, str):
        return ()
    core = v.strip().lstrip("v").split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if not 1 <= len(parts) <= 3:
        return ()
    try:
        nums = tuple(int(p) for p in parts)
    except ValueError:
        return ()
    return nums + (0,) * (3 - len(nums))


def newer(a, b) -> bool:
    """a is a strictly greater semver than b (False when either does not parse)."""
    ta, tb = version_tuple(a), version_tuple(b)
    return bool(ta) and bool(tb) and ta > tb
