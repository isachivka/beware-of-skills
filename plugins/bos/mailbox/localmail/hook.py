"""`mailbox hook codex <event>`: a Codex command hook that registers an in-terminal Codex (kind codex-hooked).

Codex runs it with the hook's JSON on stdin (`session_id`, `cwd`, `hook_event_name`, ...). It finds the pid of the
codex process among its ancestors, posts {event, thread_id, cwd, pid} to POST /hook/codex and always exits 0
within BUDGET seconds, printing nothing (Codex reads a hook's stdout and treats exit 2 as a block).
"""
import io
import json
import os
import select
import subprocess
import sys
import time
from typing import Callable, Optional, Tuple

from . import client, paths, server

EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
BUDGET = 2.0
MAX_HOPS = 32


def ps_parent(pid: int) -> Optional[Tuple[int, str]]:
    """(parent pid, executable) of a process, from `ps -o ppid=,comm=`; None if there is no such process."""
    try:
        r = subprocess.run(
            ["ps", "-o", "ppid=,comm=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = r.stdout.decode("utf-8", "replace").strip().split(None, 1)
    if r.returncode != 0 or len(parts) != 2:
        return None
    try:
        return int(parts[0]), parts[1].strip()
    except ValueError:
        return None


def find_codex_pid(start: Optional[int] = None, ps: Callable = ps_parent, deadline: Optional[float] = None) -> Optional[int]:
    """The first process from `start` (default: our parent) upwards whose executable basename is `codex`."""
    pid = os.getppid() if start is None else start
    seen = set()
    for _ in range(MAX_HOPS):
        if pid <= 1 or pid in seen or (deadline is not None and time.monotonic() > deadline):
            return None
        seen.add(pid)
        info = ps(pid)
        if info is None:
            return None
        ppid, comm = info
        if os.path.basename(comm.rstrip("/")).lstrip("-") == "codex":
            return pid
        pid = ppid
    return None


STDIN_TIMEOUT = 1.0
STDIN_MAX = 1 << 20


def _read_stdin(stdin, timeout: float) -> str:
    """All of stdin up to EOF, giving up after `timeout` seconds (Codex might keep it open)."""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return stdin.read()
    deadline = time.monotonic() + timeout
    chunks, size = [], 0
    while size < STDIN_MAX:
        left = deadline - time.monotonic()
        if left <= 0:
            return ""  # incomplete: treat as no payload
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            return ""
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks).decode("utf-8")


def read_payload(stdin, timeout: float = STDIN_TIMEOUT) -> dict:
    """The hook's JSON object from stdin; {} when there is none, it is not JSON, or it does not come in time."""
    try:
        if stdin is None or stdin.isatty():
            return {}
        d = json.loads(_read_stdin(stdin, timeout) or "{}")
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return d if isinstance(d, dict) else {}


def run(event: Optional[str], stdin=None, state_dir=None, budget: float = BUDGET) -> int:
    deadline = time.monotonic() + budget
    payload = read_payload(sys.stdin if stdin is None else stdin)
    event = event or payload.get("hook_event_name")
    tid = payload.get("session_id") or payload.get("thread_id")
    if event not in EVENTS or not isinstance(tid, str) or not tid:
        return 0
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()
    body = {
        "event": event,
        "thread_id": tid,
        "cwd": cwd,
        "pid": find_codex_pid(deadline=deadline - 0.5),
        "pane_id": os.environ.get("AGTERM_PANE_ID") or None,
    }

    def post():
        left = max(0.1, deadline - time.monotonic())
        client.call("POST", "/hook/codex", body, state_dir=state_dir, timeout=left)

    try:
        post()
    except client.NotRunning:
        if event == "SessionEnd":
            return 0
        sd = state_dir if state_dir is not None else paths.state_dir()
        try:
            server.detach(sd, wait=max(0.0, deadline - time.monotonic() - 0.2))
            post()
        except (server.ServerError, client.ClientError, OSError):
            pass  # it is up for the next event
    except client.ClientError:
        pass
    return 0


def main(argv, state_dir=None) -> int:
    """`mailbox hook <harness> <event> ...`, parsed by hand: any command line exits 0 (Codex reads non-zero as
    a block), so a stray argument never stops the person's prompt."""
    try:
        if len(argv) < 1 or argv[0] != "codex":
            return 0
        return run(argv[1] if len(argv) > 1 and not argv[1].startswith("-") else None, state_dir=state_dir)
    except BaseException:
        return 0
