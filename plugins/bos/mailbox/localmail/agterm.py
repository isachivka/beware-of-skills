"""Names from agterm: which tab and pane each session runs in, and what it is called there."""
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import names

SWITCH_ENV = "MAILBOX_AGTERM"  # "off": never ask agterm
TIMEOUT = 5.0
AGENTS = ("claude", "codex")
# launchd gives the server a bare PATH
PLACES = (
    "/opt/homebrew/bin/agtermctl",
    "/usr/local/bin/agtermctl",
    "/Applications/agterm.app/Contents/MacOS/agtermctl",
)
_FOREGROUND = {"left": "foreground", "right": "splitForeground", "scratch": "scratchForeground"}


class AgtermError(Exception):
    pass


@dataclass
class Pane:
    id: str
    tab: str
    kind: str  # left | right | scratch
    name: str  # the tab's name in the sidebar
    named: bool  # False: the person never named the tab, it shows the terminal title
    argv: List[str] = field(default_factory=list)


def find_ctl() -> Optional[str]:
    if os.environ.get(SWITCH_ENV) == "off":
        return None
    return shutil.which("agtermctl") or next((p for p in PLACES if os.access(p, os.X_OK)), None)


def _call(ctl: str, *args: str) -> dict:
    try:
        r = subprocess.run(
            [ctl] + list(args) + ["--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=TIMEOUT,
        )
        out = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise AgtermError("%s %s: %s" % (ctl, args[0], e))
    if r.returncode != 0 or not isinstance(out, dict) or not out.get("ok"):
        raise AgtermError("%s %s failed (exit %d)" % (ctl, args[0], r.returncode))
    return out.get("result") or {}


def parse_tree(result: dict) -> List[Pane]:
    out = []
    for w in (result.get("tree") or {}).get("workspaces") or []:
        for t in w.get("sessions") or []:
            name = t.get("name") or ""
            for s in t.get("surfaces") or []:
                kind = s.get("kind")
                if s.get("paneID") and kind in _FOREGROUND:
                    argv = t.get(_FOREGROUND[kind]) or []
                    out.append(Pane(s["paneID"], t.get("id") or "", kind, name, name != t.get("title"), argv))
    return out


def read(ctl: str) -> List[Pane]:
    """The panes of every open window (`tree` alone shows only the frontmost one)."""
    windows = [w for w in _call(ctl, "window", "list").get("windows") or [] if w.get("open", True) and w.get("id")]
    if not windows:
        return parse_tree(_call(ctl, "tree"))
    return [p for w in windows for p in parse_tree(_call(ctl, "tree", "--window", w["id"]))]


def ps_table() -> Dict[int, Tuple[int, str]]:
    """pid -> (parent pid, executable) of every process; {} if ps fails."""
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,comm="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return table


def is_nested(pid: int, table: Dict[int, Tuple[int, str]]) -> bool:
    """Whether the agent at (or right above) `pid` was started from inside another agent."""
    agents, seen = 0, set()
    while pid > 1 and pid in table and pid not in seen:
        seen.add(pid)
        pid, comm = table[pid]
        if os.path.basename(comm.rstrip("/")).lstrip("-") in AGENTS:
            agents += 1
    return agents > 1


def _resumed(argv: List[str]) -> Optional[str]:
    """The session id a pane's command line resumes; None for a fork, which runs under a new id."""
    if "--fork-session" in argv:
        return None
    for i, a in enumerate(argv):
        if a.startswith("--resume="):
            return a.split("=", 1)[1]
        if a in ("--resume", "-r", "resume") and i + 1 < len(argv):
            return argv[i + 1]
    return None


def plan(panes: Iterable[Pane], sessions: Iterable) -> Dict[str, Optional[str]]:
    """Session id -> the name its tab gives it, or None where its title names it. Sessions in no known pane are
    left out. `sessions` are the live ones, oldest first."""
    panes = list(panes)
    by_id = {p.id: p for p in panes}
    by_resume = {r: p for p in panes for r in [_resumed(p.argv)] if r}
    tabs: Dict[str, list] = {}
    for s in sessions:
        p = by_id.get(s.pane) if s.pane else by_resume.get(s.id)
        if p is not None:
            tabs.setdefault(p.tab, []).append((s, p))
    out: Dict[str, Optional[str]] = {}
    for members in tabs.values():
        first = next((s for s, p in members if p.kind == "left" and not s.nested), None)
        tab = members[0][1]
        base = names.slug(tab.name)
        if not tab.named and first is not None and first.title:
            base = names.slug(first.title) or base
        for s, p in members:
            if s is first:
                out[s.id] = base if tab.named and base else None
            elif base:
                out[s.id] = "%s-%s-%s" % (base, "claude" if s.harness == "claude-code" else "codex", p.kind)
    return out
