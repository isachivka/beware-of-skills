"""Session registry: identity, names, aliases, tags, liveness."""
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import names as _names
from . import paths

LIVE_WINDOW = 15.0
PRUNE_AFTER = 3600.0
OFFLINE_END = 3600.0  # a Claude Code session not heard from this long is ended (closed pane, crash, SIGKILL)
ORPHAN_GRACE = 3600.0
MAX_ALIASES = 16
MAX_TAGS = 8
MIN_PREFIX = 6
HARNESSES = ("claude-code", "codex", "codex-hooked")
ACTIVITIES = ("running", "waiting", "idle")


class RegistryError(Exception):
    pass


class NameRefused(RegistryError):
    pass


class NotFound(RegistryError):
    pass


@dataclass
class Session:
    id: str
    harness: str
    cwd: str
    name: str
    short: str
    branch: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    explicit: bool = False
    tags: Dict[str, str] = field(default_factory=dict)
    title: Optional[str] = None
    load_id: Optional[str] = None
    last_seen: float = 0.0
    ended: bool = False
    ended_at: Optional[float] = None
    activity: str = "idle"
    pid: Optional[int] = None
    pane: Optional[str] = None  # agterm pane id
    nested: bool = False  # started from inside another agent
    tab: bool = False  # named by its agterm tab
    given: Optional[str] = None  # the name set by hand while the tab's name is shown


def default_git_branch(cwd: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    branch = out.stdout.decode("utf-8", "replace").strip()
    if not branch or branch == "HEAD":
        return None
    return branch


def default_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class Registry:
    def __init__(
        self,
        state_dir: Path,
        clock: Callable[[], float] = time.time,
        git_branch: Callable[[str], Optional[str]] = default_git_branch,
        pid_alive: Callable[[int], bool] = default_pid_alive,
    ):
        self._dir = Path(state_dir)
        self._clock = clock
        self._git_branch = git_branch
        self._pid_alive = pid_alive
        self._lock = threading.RLock()
        self._loaded_at = clock()
        self._sessions: Dict[str, Session] = {}
        saved = paths.read_json(self._dir / "names.json", {})
        self._saved: Dict[str, dict] = saved if isinstance(saved, dict) else {}

    # ---- persistence -------------------------------------------------

    def _persist(self, s: Session) -> None:
        self._saved[s.id] = {
            "name": s.name,
            "aliases": list(s.aliases),
            "explicit": s.explicit,
            "tags": dict(s.tags),
            "tab": s.tab,
            "given": s.given,
        }
        self._write()

    def _write(self) -> None:
        data = json.dumps(self._saved, sort_keys=True, indent=1).encode("utf-8")
        paths.atomic_write(self._dir / "names.json", data)

    # ---- names -------------------------------------------------------

    def _held_by_other(self, name: str, sid: str) -> bool:
        in_grace = self._clock() - self._loaded_at <= ORPHAN_GRACE
        for oid, e in self._saved.items():
            if oid == sid or (oid not in self._sessions and not in_grace):
                continue
            if (e.get("name") == name or name in e.get("aliases", [])):
                return True
        return False

    def _free_name(self, base: str, sid: str) -> str:
        cand = base
        n = 1
        while self._held_by_other(cand, sid):
            n += 1
            suffix = "-%d" % n
            cand = base[: _names.MAX_NAME - len(suffix)] + suffix
        return cand

    def _live_names(self) -> str:
        return ", ".join(sorted(s.name for s in self._sessions.values() if self._is_live(s)))

    # ---- lifecycle ---------------------------------------------------

    def register(
        self,
        id: str,
        harness: str,
        cwd: str,
        load_id: Optional[str] = None,
        title: Optional[str] = None,
        pid: Optional[int] = None,
    ) -> Session:
        with self._lock:
            now = self._clock()
            s = self._sessions.get(id)
            if s is not None:
                s.harness, s.cwd = harness, cwd
                s.last_seen = now
                s.ended, s.ended_at = False, None
                if load_id is not None:
                    s.load_id = load_id
                if pid is not None:
                    s.pid = pid
                if title is not None:
                    self._apply_title(s, title)
                self._persist(s)
                return s
            branch = self._git_branch(cwd)
            saved = self._saved.get(id)
            explicit, aliases, tags = False, [], {}
            tab, given = False, None
            name = None
            if saved:
                tags = dict(saved.get("tags", {}))
                sn = saved.get("name")
                if sn and not self._held_by_other(sn, id):
                    name = sn
                    explicit = bool(saved.get("explicit"))
                    aliases = [a for a in saved.get("aliases", []) if not self._held_by_other(a, id)]
                    tab = bool(saved.get("tab"))
                    given = saved.get("given") if saved.get("given") in aliases else None
            if name is None:
                name = self._free_name(_names.provisional_name(cwd, branch), id)
            taken = set(x.short for x in self._sessions.values())
            s = Session(
                id=id,
                harness=harness,
                cwd=cwd,
                name=name,
                short=_names.short_code(id, taken),
                branch=branch,
                aliases=aliases,
                explicit=explicit,
                tags=tags,
                load_id=load_id,
                last_seen=now,
                pid=pid,
                tab=tab,
                given=given,
            )
            self._sessions[id] = s
            if title is not None:
                self._apply_title(s, title, keep_old=False)
            self._persist(s)
            return s

    def _get(self, id: str) -> Session:
        s = self._sessions.get(id)
        if s is None:
            raise NotFound("unknown session id %s; live sessions: %s" % (id, self._live_names()))
        return s

    def get(self, id: str) -> Optional[Session]:
        """The session with exactly this id, or None."""
        with self._lock:
            return self._sessions.get(id)

    def name_of(self, id: str) -> Optional[str]:
        """The name of a session, or the name saved for its id (not registered again since a restart)."""
        with self._lock:
            s = self._sessions.get(id)
            if s is not None:
                return s.name
            saved = self._saved.get(id)
            return saved.get("name") if isinstance(saved, dict) else None

    def touch(self, id: str) -> None:
        with self._lock:
            s = self._get(id)
            if not s.ended:
                s.last_seen = self._clock()

    def end(self, id: str) -> None:
        with self._lock:
            s = self._get(id)
            if not s.ended:
                s.ended, s.ended_at = True, self._clock()
                self._persist(s)

    def set_activity(self, id: str, activity: str) -> None:
        with self._lock:
            if activity not in ACTIVITIES:
                raise RegistryError("activity must be one of %s" % ", ".join(ACTIVITIES))
            self._get(id).activity = activity

    # ---- titles, rename, tags ----------------------------------------

    def _apply_title(self, s: Session, title: str, keep_old: bool = True) -> None:
        s.title = title
        if s.explicit or s.tab:
            return
        new = _names.slug(title)
        if not new or new == s.name:
            return
        if new in s.aliases:
            s.aliases.remove(new)
        new = self._free_name(new, s.id)
        if keep_old:
            s.aliases.append(s.name)
        self._trim_aliases(s)
        s.name = new

    @staticmethod
    def _trim_aliases(s: Session) -> None:
        while len(s.aliases) > MAX_ALIASES:
            s.aliases.remove(next(a for a in s.aliases if a != s.given))

    # ---- agterm tabs ---------------------------------------------------

    def place(self, id: str, pane: Optional[str], nested: bool) -> None:
        with self._lock:
            s = self._get(id)
            s.pane, s.nested = pane, nested

    def _yield_name(self, name: str, sid: str) -> None:
        """A tab's name moves on from the sessions that ended under it."""
        for o in self._sessions.values():
            if o.id == sid or not o.ended or (o.name != name and name not in o.aliases):
                continue
            o.aliases = [a for a in o.aliases if a != name]
            if o.name == name:
                o.name = o.id
            if o.given == name:
                o.given = None
            o.explicit = o.explicit and o.given is not None
            self._persist(o)

    def apply_tab(self, id: str, base: Optional[str]) -> bool:
        """Name a session after its agterm tab; None gives it back the name it has without one. Whether the
        name changed."""
        with self._lock:
            s = self._get(id)
            old = s.name
            if base is None:
                if not s.tab:
                    return False
                s.tab = False
                if s.given is not None:
                    s.aliases.remove(s.given)
                    s.aliases.append(s.name)
                    s.name, s.given = s.given, None
                elif s.title is not None:
                    self._apply_title(s, s.title)
                self._persist(s)
                return s.name != old
            self._yield_name(base, id)
            want = self._free_name(base, id)
            if s.tab and want == s.name:
                return False
            if s.explicit and not s.tab and want != s.name:
                s.given = s.name
            s.tab = True
            if want != s.name:
                if want in s.aliases:
                    s.aliases.remove(want)
                if s.given == want:
                    s.given = None
                s.aliases.append(s.name)
                self._trim_aliases(s)
                s.name = want
            self._persist(s)
            return s.name != old

    def set_title(self, id: str, title: str) -> None:
        with self._lock:
            s = self._get(id)
            self._apply_title(s, title)
            self._persist(s)

    def rename(self, ref: str, new: str) -> Session:
        with self._lock:
            s = self.resolve(ref)
            err = _names.check_name(new)
            if err:
                raise NameRefused("cannot rename to %r: %s" % (new, err))
            if self._held_by_other(new, s.id):
                raise NameRefused(
                    "cannot rename to %r: already taken; live sessions: %s" % (new, self._live_names())
                )
            if new in s.aliases:
                s.aliases.remove(new)
            if s.tab:  # the tab's name stays the one shown
                s.given = new if new != s.name else None
                if s.given:
                    s.aliases.append(new)
                    self._trim_aliases(s)
            else:
                s.name = new
            s.explicit = True
            self._persist(s)
            return s

    def tag(self, ref: str, tags: Dict[str, str]) -> Session:
        with self._lock:
            s = self.resolve(ref)
            merged = dict(s.tags)
            for k, v in tags.items():
                if v == "":
                    merged.pop(k, None)
                else:
                    merged[str(k)] = str(v)
            if len(merged) > MAX_TAGS:
                raise RegistryError("a session holds at most %d tags" % MAX_TAGS)
            s.tags = merged
            self._persist(s)
            return s

    # ---- lookup ------------------------------------------------------

    def resolve(self, ref: str) -> Session:
        with self._lock:
            sessions = list(self._sessions.values())
            s = self._sessions.get(ref)
            if s is not None:
                return s
            for s in sessions:
                if s.name == ref:
                    return s
            for s in sessions:
                if ref in s.aliases:
                    return s
            if len(ref) >= MIN_PREFIX:
                hits = [s for s in sessions if s.id.startswith(ref)]
                if len(hits) == 1:
                    return hits[0]
                if len(hits) > 1:
                    raise NotFound(
                        "%r is ambiguous; candidates: %s" % (ref, ", ".join(sorted(h.name for h in hits)))
                    )
            for s in sessions:
                if s.short == ref:
                    return s
            raise NotFound("no session named %s; live sessions: %s" % (ref, self._live_names()))

    def _is_live(self, s: Session) -> bool:
        if s.ended:
            return False
        if self._clock() - s.last_seen <= LIVE_WINDOW:
            return True
        return s.harness == "codex-hooked" and s.pid is not None and self._pid_alive(s.pid)

    def is_live(self, s: Session) -> bool:
        with self._lock:
            return self._is_live(s)

    def live(self) -> List[Session]:
        with self._lock:
            return [s for s in self._sessions.values() if self._is_live(s)]

    def all(self) -> List[Session]:
        with self._lock:
            return list(self._sessions.values())

    def offline_clock_restart(self) -> None:
        """After the machine slept (the server did not tick), offline Claude Code sessions get a fresh
        OFFLINE_END: they had no chance to send a heartbeat."""
        with self._lock:
            floor = self._clock() - LIVE_WINDOW - 0.001
            for s in self._sessions.values():
                if not s.ended and s.harness == "claude-code" and s.last_seen < floor:
                    s.last_seen = floor

    def prune(self) -> Dict[str, str]:
        """End sessions that are gone (a codex-hooked pid that died; a Claude Code session offline for over
        OFFLINE_END) and forget those ended over PRUNE_AFTER ago. The sessions ended now: id -> why."""
        ended: Dict[str, str] = {}
        with self._lock:
            now = self._clock()
            changed = False
            for s in list(self._sessions.values()):
                if (
                    not s.ended
                    and s.harness == "codex-hooked"
                    and s.pid is not None
                    and now - s.last_seen > LIVE_WINDOW
                    and not self._pid_alive(s.pid)
                ):
                    s.ended, s.ended_at = True, now
                    ended[s.id] = "process gone"
                elif not s.ended and s.harness == "claude-code" and now - s.last_seen > OFFLINE_END:
                    s.ended, s.ended_at = True, now
                    ended[s.id] = "offline"
                    self._persist(s)
                if s.ended and s.ended_at is not None and now - s.ended_at > PRUNE_AFTER:
                    del self._sessions[s.id]
                    self._saved.pop(s.id, None)
                    changed = True
            if changed:
                self._write()
        return ended
