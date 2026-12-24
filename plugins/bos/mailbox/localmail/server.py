"""The per-user server: single instance, TCP (Claude module) and Unix socket listeners, routes, stream, tick."""
import errno
import fcntl
import http.server
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import MIN_PROTOCOL, PROTOCOL, VERSION, agterm, client, codex, frames, guard, mcp, newer, paths
from .messages import Message, MessageStore, Party, SendError
from .registry import NameRefused, NotFound, Registry, RegistryError, Session

PING_INTERVAL = 10.0
TICK_INTERVAL = 10.0
TABS_INTERVAL = 10.0
TABS_MIN_GAP = 1.0  # sessions registering together share one look at agterm
LOCK_WAIT = 5.0
DETACH_WAIT = 10.0
MAX_BODY = 1 << 20
LOG_CAP = 1 << 20
STREAM_SLICE = 0.5
IDLE_TIMEOUT = 120.0
SUN_PATH_MAX = 103 if sys.platform == "darwin" else 107

PKG_DIR = str(Path(__file__).resolve().parent.parent)
MAILBOX_BIN = str(Path(PKG_DIR).parent / "bin" / "mailbox")

RELOADED = "session reloaded before delivery"
ENDED = "session ended before delivery"
OFFLINE = "session went offline before delivery"
EVENT_ACTIVITY = {"turn-start": "running", "turn-end": "idle", "dialog-open": "waiting", "dialog-closed": "running"}
EVENT_TYPES = tuple(EVENT_ACTIVITY) + ("title",)
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
HOOK_ACTIVITY = {"SessionStart": "idle", "UserPromptSubmit": "running", "Stop": "idle"}
REEXEC_DELAY = 0.2
TAKEOVER_TRIES = 5  # a client may start yet another server in the gap; ask each one
SLEPT_GAP = 60.0  # no tick for this long: the machine slept
REEXEC_WANTED_ENV = "MAILBOX_REEXEC_WANTED"
REEXEC_LOCK_ENV = "MAILBOX_REEXEC_LOCK_FD"  # daemon.lock held across a re-exec: no other server starts in the gap

# Runs in its own session (setsid); forks once more so the server is no session leader and the
# caller's child exits at once (nothing left to reap, no controlling terminal ever again).
_CHILD = (
    "import os, sys\n"
    "if os.fork():\n"
    "    os._exit(0)\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from localmail import server\n"
    "sys.exit(server.run(sys.argv[2], log=True))\n"
)


class _StreamSlot(object):
    """The one open stream of a session."""

    def __init__(self, load: str, conn):
        self.load = load
        self.conn = conn
        self.superseded = threading.Event()
        self.done = threading.Event()

    def supersede(self) -> None:
        self.superseded.set()
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class ServerError(Exception):
    pass


class AlreadyRunning(ServerError):
    def __init__(self, pid):
        super().__init__("already running (pid %s)" % pid)
        self.pid = pid


class HttpError(Exception):
    def __init__(self, status: int, error: str, **extra):
        super().__init__(error)
        self.status = status
        self.body = dict(error=error, **extra)


# ---- log -------------------------------------------------------------


class Log(object):
    """Line log to daemon.log (truncated past LOG_CAP) or to stderr."""

    def __init__(self, path: Optional[Path]):
        self._lock = threading.Lock()
        self._fd = None
        self._closed = False
        if path is not None:
            self._fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def __call__(self, fmt: str, *args) -> None:
        line = time.strftime("%Y-%m-%dT%H:%M:%S ") + (fmt % args if args else fmt) + "\n"
        data = line.encode("utf-8", "replace")
        with self._lock:
            if self._closed:
                return
            if self._fd is None:
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except (OSError, ValueError):
                    pass
                return
            try:
                if os.fstat(self._fd).st_size > LOG_CAP:
                    os.ftruncate(self._fd, 0)
                os.write(self._fd, data)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


# ---- HTTP plumbing -----------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = IDLE_TIMEOUT
    listener = "?"

    def log_message(self, fmt, *args):  # the app logs requests itself, never headers
        pass

    def address_string(self):
        return self.listener

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        app = self.server.app
        status = 500
        self._unread = method == "POST" or (self.headers.get("Content-Length") or "0").strip() != "0"
        try:
            if self.listener == "tcp":
                bad = guard.check(self.headers, app.port, app.token)
                if bad:
                    raise HttpError(bad[0], bad[1])
            body = self._body() if method == "POST" else None
            url = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(url.query))
            status, out = app.route(self.listener, method, url.path, query, body, self)
            if status is None:  # streamed
                status = 200
                return
            self._send(status, out, close=self._unread)
        except HttpError as e:
            status = e.status
            self._send(e.status, e.body, close=self._unread)
        except Exception:
            app.log("error in %s %s:\n%s", method, self.path.split("?")[0], traceback.format_exc())
            status = 500
            self._send(500, {"error": "internal server error; see daemon.log"}, close=True)
        finally:
            app.log("%s %s %s %d", self.listener, method, self.path.split("?")[0], status)

    def _body(self) -> dict:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raise HttpError(411, "send a Content-Length; chunked bodies are not accepted")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HttpError(400, "bad Content-Length")
        if n < 0:
            raise HttpError(400, "bad Content-Length")
        if n > MAX_BODY:
            raise HttpError(413, "request body over %d bytes" % MAX_BODY)
        raw = self.rfile.read(n) if n > 0 else b""
        self._unread = False
        if not raw:
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise HttpError(400, "body is not valid JSON")
        if not isinstance(body, dict):
            raise HttpError(400, "body must be a JSON object")
        return body

    def _send(self, status: int, body: Any, close: bool = False) -> None:
        """A JSON answer; body None sends no body at all (202 to an MCP notification)."""
        data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.close_connection = True


class _TcpHandler(_Handler):
    listener = "tcp"


class _UnixHandler(_Handler):
    listener = "unix"


class _TcpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):  # skip getfqdn() of HTTPServer
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


# ---- request helpers ----------------------------------------------------


def _str(body: dict, key: str, required: bool = True) -> Optional[str]:
    v = body.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v:
        raise HttpError(400, "%s must be a non-empty string" % key)
    return v


def _int(body: dict, key: str) -> int:
    v = body.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise HttpError(400, "%s must be an integer" % key)
    return v


def _pid(body: dict) -> Optional[int]:
    pid = body.get("pid")
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0):
        raise HttpError(400, "pid must be a positive integer or null")
    return pid


def _tags(body: dict) -> Dict[str, str]:
    t = body.get("tags")
    if not isinstance(t, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in t.items()):
        raise HttpError(400, "tags must be an object of strings")
    return t


def _registry_call(fn, *args):
    try:
        return fn(*args)
    except NameRefused as e:
        raise HttpError(409, str(e))
    except NotFound as e:
        raise HttpError(404, str(e))
    except RegistryError as e:
        raise HttpError(400, str(e))


# ---- the server ---------------------------------------------------------


class Server(object):
    def __init__(
        self,
        state_dir,
        log: bool = True,
        ping_interval: float = PING_INTERVAL,
        tick_interval: float = TICK_INTERVAL,
        lock_wait: float = LOCK_WAIT,
        codex_socket: Optional[str] = None,
        codex_opts: Optional[dict] = None,
        reexec: Optional[List[str]] = None,
        takeover: bool = False,
        tabs: Optional[Callable[[], List[agterm.Pane]]] = None,
        tabs_interval: float = TABS_INTERVAL,
    ):
        self.dir = Path(state_dir)
        self._log_to_file = log
        self.ping_interval = ping_interval
        self.tick_interval = tick_interval
        self.lock_wait = lock_wait
        self.takeover = takeover  # launchd's instance: a server already running is asked to stop, not obeyed
        self.codex_socket = codex_socket
        self.codex_opts = dict(codex_opts or {})
        self.adapter: Optional[codex.CodexAdapter] = None
        # argv to exec when a newer module registers: None = `<~/.local/bin/mailbox> daemon` if that exists, [] = never
        self.reexec = reexec
        self.reexec_pending: Optional[Tuple[List[str], str]] = None  # (argv, wanted version), set once
        self._reexec_floor: Optional[str] = None  # a version an earlier re-exec wanted and did not reach
        self.mcp = mcp.McpService(self)
        self.log = Log(None)
        self.port = 0
        self.token = ""
        self.registry: Optional[Registry] = None
        self.store: Optional[MessageStore] = None
        self.started_at = 0.0
        self.stopped = threading.Event()
        self._stopping = threading.Event()
        self._stop_lock = threading.Lock()
        self._lock = threading.Lock()
        self._streams: Dict[str, "_StreamSlot"] = {}
        self._seq: Dict[str, Tuple[str, int]] = {}
        self._last_tick = 0.0
        self._read_tabs = tabs  # None: ask the agterm on this machine, if there is one
        self.tabs_interval = tabs_interval
        self._tabs_wake = threading.Event()
        self._tabs_error: Optional[str] = None
        self._lock_fd: Optional[int] = None
        self._tcp = None
        self._unix = None
        self._threads = []
        self._started = False
        self.sock_path = self.dir / "daemon.sock"
        self._tcp_routes = {
            "/m/register": ("POST", self._m_register),
            "/m/heartbeat": ("POST", self._m_heartbeat),
            "/m/event": ("POST", self._m_event),
            "/m/delivery": ("POST", self._m_delivery),
            "/m/send": ("POST", self._m_send),
            "/m/name": ("POST", self._m_name),
            "/m/tag": ("POST", self._m_tag),
            "/m/sessions": ("GET", self._m_sessions),
            "/m/end": ("POST", self._m_end),
        }
        self._unix_routes = {
            "/status": ("GET", self._status),
            "/sessions": ("GET", self._sessions),
            "/send": ("POST", self._send),
            "/name": ("POST", self._name),
            "/tag": ("POST", self._tag),
            "/hook/codex": ("POST", self._hook_codex),
            "/shutdown": ("POST", self._shutdown),
        }

    # ---- start / stop ----------------------------------------------

    def start(self) -> None:
        n = len(os.fsencode(str(self.sock_path)))
        if n > SUN_PATH_MAX:
            raise ServerError(
                "socket path too long (%d bytes, at most %d): %s; set MAILBOX_HOME to a shorter folder"
                % (n, SUN_PATH_MAX, self.sock_path)
            )
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._acquire_lock()
        try:
            if self._log_to_file:
                self.log = Log(self.dir / "daemon.log")
            self.log("starting mailbox %s (pid %d, protocol %d)", VERSION, os.getpid(), PROTOCOL)
            wanted = os.environ.pop(REEXEC_WANTED_ENV, None)
            if wanted and newer(wanted, VERSION):
                self._reexec_floor = wanted
                self.log("re-exec did not reach %s (this is %s); not re-execing again for it", wanted, VERSION)
            self.token = guard.load_or_create_token(self.dir)
            self.registry = Registry(self.dir)
            self.store = MessageStore(
                self.registry, self.dir, can_receive=self._can_receive, log=lambda *a: self.log(*a)
            )
            self.store.load()
            self.adapter = codex.CodexAdapter(
                self.registry,
                self.store,
                self.codex_socket or codex.default_socket_path(),
                log=self.log,
                on_end=self._ended,
                **self.codex_opts
            )
            self._bind()
            self.started_at = time.time()
            info = {"port": self.port, "pid": os.getpid(), "version": VERSION, "protocol": PROTOCOL}
            paths.atomic_write(self.dir / "daemon.json", json.dumps(info).encode("utf-8"))
        except BaseException:
            self._close_listeners()
            self._release_lock()
            raise
        self._started = True
        serve = [lambda srv=srv: srv.serve_forever(poll_interval=0.1) for srv in (self._tcp, self._unix)]
        for target in serve + [self._tick_loop, self._tabs_loop, self.adapter.run]:
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        self.log("listening on 127.0.0.1:%d and %s", self.port, self.sock_path)

    def _inherited_lock(self) -> bool:
        """Take over daemon.lock from the server that re-exec'd into this process (same lock file only)."""
        raw = os.environ.pop(REEXEC_LOCK_ENV, None)
        if not raw:
            return False
        try:
            fd = int(raw)
            st, want = os.fstat(fd), os.stat(str(self.dir / "daemon.lock"))
            if (st.st_dev, st.st_ino) != (want.st_dev, want.st_ino):
                return False
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # ours already: the same open file
            os.set_inheritable(fd, False)
        except (ValueError, OSError):
            return False
        self._lock_fd = fd
        return True

    def _acquire_lock(self) -> None:
        if self._inherited_lock():
            return
        fd = os.open(str(self.dir / "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.lock_wait
        asked = 0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._lock_fd = fd
                return
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    os.close(fd)
                    raise ServerError("cannot lock %s: %s" % (self.dir / "daemon.lock", e))
            st = client.ping(self.dir, timeout=0.5)
            if st is not None and self.takeover and asked < TAKEOVER_TRIES:
                asked += 1
                note = Log(self.dir / "daemon.log") if self._log_to_file else self.log
                note("asked the running server (pid %s) to stop: launchd runs this one (pid %d)", st.get("pid"),
                     os.getpid())
                if note is not self.log:
                    note.close()
                try:
                    client.call("POST", "/shutdown", {}, state_dir=self.dir)
                except Exception:
                    pass
                deadline = max(deadline, time.monotonic() + self.lock_wait)
                time.sleep(0.2)
                continue
            if st is not None:
                os.close(fd)
                raise AlreadyRunning(st.get("pid"))
            if time.monotonic() >= deadline:
                os.close(fd)
                raise ServerError(
                    "another process holds %s but does not answer on %s" % (self.dir / "daemon.lock", self.sock_path)
                )
            time.sleep(0.1)

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _bind(self) -> None:
        try:
            os.unlink(str(self.sock_path))  # stale: we hold the lock, so no live server owns it
            self.log("removed stale socket %s", self.sock_path)
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            self._unix = _UnixServer(str(self.sock_path), _UnixHandler)
        finally:
            os.umask(old)
        os.chmod(str(self.sock_path), 0o600)
        self._unix.app = self
        self._tcp = _TcpServer(("127.0.0.1", 0), _TcpHandler)
        self._tcp.app = self
        self.port = self._tcp.server_address[1]

    def _close_listeners(self) -> None:
        for s in (self._tcp, self._unix):
            if s is not None:
                s.server_close()

    def stop(self) -> None:
        with self._stop_lock:
            if not self._started or self.stopped.is_set():
                return
            self.log("stopping")
            self._stopping.set()
            self._tabs_wake.set()
            self.adapter.stop()
            for s in (self._tcp, self._unix):
                s.shutdown()
            self._close_listeners()
            self.store.persist_all()
            info = paths.read_json(self.dir / "daemon.json", {})
            if isinstance(info, dict) and info.get("pid") == os.getpid():
                try:
                    os.unlink(str(self.dir / "daemon.json"))
                except OSError:
                    pass
            try:
                os.unlink(str(self.sock_path))
            except OSError:
                pass
            if self.reexec_pending is None:
                self._release_lock()  # a re-exec keeps it: run() hands it to the new program
            self.log("stopped")
            self.log.close()
            self.stopped.set()

    def _tick_loop(self) -> None:
        while not self._stopping.wait(self.tick_interval):
            try:
                self.tick()
            except Exception:
                self.log("tick failed:\n%s", traceback.format_exc())

    def tick(self) -> None:
        now = time.time()
        if self._last_tick and now - self._last_tick > max(SLEPT_GAP, 3 * self.tick_interval):
            self.log("no tick for %.0f s (machine asleep?): offline sessions get a fresh hour", now - self._last_tick)
            self.registry.offline_clock_restart()
        self._last_tick = now
        before = [s.id for s in self.registry.all() if not s.ended]
        why = self.registry.prune()
        for sid in before:
            s = self.registry.get(sid)
            if s is None or s.ended:
                if why.get(sid) == "offline":
                    self._ended(sid, OFFLINE, "offline")
                else:
                    self._ended(sid)

    # ---- agterm tabs -------------------------------------------------

    def _tabs_loop(self) -> None:
        while not self._stopping.is_set():
            self._tabs_wake.wait(self.tabs_interval)
            self._tabs_wake.clear()
            if self._stopping.is_set():
                return
            try:
                self.sync_tabs()
            except Exception:
                self.log("agterm names failed:\n%s", traceback.format_exc())
            self._stopping.wait(min(TABS_MIN_GAP, self.tabs_interval))

    def sync_tabs(self) -> None:
        """Name the live sessions after their agterm tabs. While agterm does not answer, names stay."""
        live = self.registry.live()
        if not live:
            return
        read = self._read_tabs
        if read is None:
            ctl = agterm.find_ctl()
            if ctl is None:
                return
            read = lambda: agterm.read(ctl)  # noqa: E731
        try:
            panes = read()
        except agterm.AgtermError as e:
            if self._tabs_error is None:
                self.log("agterm does not answer, names stay: %s", e)
            self._tabs_error = str(e)
            return
        self._tabs_error = None
        for sid, base in agterm.plan(panes, live).items():
            try:
                if self.registry.apply_tab(sid, base):
                    self.log("session %s is now %s", sid, self.registry.name_of(sid))
            except NotFound:
                pass  # pruned meanwhile

    def _place(self, sid: str, b: dict, pid: Optional[int]) -> None:
        """Note the agterm pane a registration came from. No pane_id key: an older module, nothing known."""
        if "pane_id" not in b:
            return
        pane = _str(b, "pane_id", required=False)
        s = self.registry.get(sid)
        if s is None:
            return
        if pane is None:
            self.registry.place(sid, None, False)
            self.registry.apply_tab(sid, None)
        elif s.pane != pane:
            nested = pid is not None and agterm.is_nested(pid, agterm.ps_table())
            self.registry.place(sid, pane, nested)
            self._tabs_wake.set()

    def _ended(self, sid: str, reason: str = ENDED, why: Optional[str] = None) -> None:
        self.store.drop_for(sid, reason)
        with self._lock:
            self._seq.pop(sid, None)
        self.log("session %s ended%s", sid, " (%s)" % why if why else "")

    # ---- routing ---------------------------------------------------

    def route(self, listener, method, path, query, body, handler):
        if listener == "unix" and path.startswith("/stream/"):
            if method != "GET":
                raise HttpError(405, "use GET for %s" % path)
            return self._stream(urllib.parse.unquote(path[len("/stream/"):]), query, handler)
        if listener == "unix" and path == "/mcp":
            if method != "POST":
                raise HttpError(405, "use POST for /mcp")
            return self.mcp.handle(body or {})
        table = self._tcp_routes if listener == "tcp" else self._unix_routes
        entry = table.get(path)
        if entry is None:
            raise HttpError(404, "no such route: %s %s" % (method, path))
        want, fn = entry
        if method != want:
            raise HttpError(405, "use %s for %s" % (want, path))
        return 200, fn(body or {}, query)

    # ---- shared ----------------------------------------------------

    def streams_open(self, sid: str) -> int:
        with self._lock:
            return 1 if sid in self._streams else 0

    def _can_receive(self, s: Session) -> Optional[str]:
        # Codex sessions have no stream: the adapter delivers to them
        if s.harness == "claude-code" and self.streams_open(s.id) == 0:
            return frames.NO_STREAM.format(name=s.name)
        return None

    def _view(self, s: Session) -> dict:
        return {
            "id": s.id,
            "short": s.short,
            "name": s.name,
            "aliases": list(s.aliases),
            "harness": s.harness,
            "cwd": s.cwd,
            "branch": s.branch,
            "tags": dict(s.tags),
            "title": s.title,
            "given": s.given,
            "activity": s.activity,
            "live": self.registry.is_live(s),
        }

    def _session_list(self) -> dict:
        ss = sorted((s for s in self.registry.all() if not s.ended), key=lambda s: s.name)
        return {"sessions": [self._view(s) for s in ss]}

    def _do_send(self, sender: Party, body: dict, kind: str) -> dict:
        to = _str(body, "to")
        text = body.get("text")
        if not isinstance(text, str):
            raise HttpError(400, "text must be a string")
        now = body.get("now", False)
        if not isinstance(now, bool):
            raise HttpError(400, "now must be true or false")
        try:
            m, note = self.store.send(sender, to, text, kind, now=now)
        except SendError as e:
            raise HttpError(400, str(e))
        out = {"message_id": m.id}
        if note:
            out["note"] = note
        return out

    # ---- module routes (TCP) -----------------------------------------

    def _module_session(self, body: dict) -> Session:
        sid = _str(body, "session_id")
        s = self.registry.get(sid)
        if s is None or s.ended:
            raise HttpError(404, "unknown session id %s; register again" % sid)
        self.registry.touch(sid)
        return s

    def _module_version(self, version: Optional[str]) -> None:
        """The one place registration looks at the module's version: a newer one than ours means the plugin was
        updated, so the server stops (queues persisted) and run() re-execs it through the wrapper, which resolves
        the newest installed copy. The register is answered first."""
        if not newer(version, VERSION) or (self._reexec_floor and not newer(version, self._reexec_floor)):
            return
        argv = self._reexec_argv()
        with self._lock:
            if self.reexec_pending is not None or self._stopping.is_set():
                return
            if not argv:
                if self._reexec_floor != version:
                    self.log("module %s is newer than server %s; no wrapper to re-exec through", version, VERSION)
                self._reexec_floor = version
                return
            self.reexec_pending = (argv, version)
        self.log("module %s is newer than server %s: re-exec through %s", version, VERSION, " ".join(argv))

        def later():
            time.sleep(REEXEC_DELAY)  # let the register answer go out first
            self.stop()

        threading.Thread(target=later, daemon=True).start()

    def _reexec_argv(self) -> List[str]:
        if self.reexec is not None:
            return list(self.reexec)
        wrapper = Path.home() / ".local" / "bin" / "mailbox"
        return [str(wrapper), "daemon"] if os.access(str(wrapper), os.X_OK) else []

    def _m_register(self, b, q):
        sid = _str(b, "session_id")
        cwd = _str(b, "cwd")
        load = _str(b, "load_id")
        harness = b.get("harness", "claude-code")
        if harness != "claude-code":
            raise HttpError(400, "harness must be claude-code on this route")
        title = _str(b, "title", required=False)
        pid = _pid(b)
        proto = _int(b, "protocol")
        if proto > PROTOCOL:
            raise HttpError(
                409,
                "protocol %d is newer than this server supports (%d); register with %d" % (proto, PROTOCOL, PROTOCOL),
                max_protocol=PROTOCOL,
            )
        if proto < MIN_PROTOCOL:
            raise HttpError(
                409,
                "protocol %d is older than this server supports (%d..%d)" % (proto, MIN_PROTOCOL, PROTOCOL),
                max_protocol=PROTOCOL,
                min_protocol=MIN_PROTOCOL,
            )
        self._module_version(b.get("module_version"))
        with self._lock:
            old = self.registry.get(sid)
            if old is not None and old.load_id is not None and old.load_id != load:
                for m in self.store.in_flight(sid):
                    self.store.report(sid, m.id, "refused", RELOADED)
                    self.log("message %s to %s refused: %s", m.id, sid, RELOADED)
            s = _registry_call(self.registry.register, sid, harness, cwd, load, title)
            self._seq[sid] = (load, 0)
        self._place(sid, b, pid)
        self.log("registered %s as %s (load %s)", sid, s.name, load)
        return {"name": s.name, "mailbox_bin": MAILBOX_BIN, "protocol": proto, "server_version": VERSION}

    def _m_heartbeat(self, b, q):
        s = self._module_session(b)
        if _str(b, "load_id") != s.load_id:
            raise HttpError(409, "session %s is registered by another load" % s.id)
        return {"name": s.name}

    def _m_event(self, b, q):
        s = self._module_session(b)
        load = _str(b, "load_id")
        seq = _int(b, "seq")
        typ = _str(b, "type")
        if typ not in EVENT_TYPES:
            raise HttpError(400, "type must be one of %s" % ", ".join(EVENT_TYPES))
        title = _str(b, "title") if typ == "title" else None
        with self._lock:
            last_load, last = self._seq.get(s.id, (None, 0))
            if load != s.load_id or (load == last_load and seq <= last):
                return {"dropped": True, "name": s.name}
            self._seq[s.id] = (load, seq)
        if typ == "title":
            _registry_call(self.registry.set_title, s.id, title)
        else:
            self.registry.set_activity(s.id, EVENT_ACTIVITY[typ])
        cur = self.registry.get(s.id)
        return {"name": cur.name if cur is not None else s.name}

    def _m_delivery(self, b, q):
        s = self._module_session(b)
        mid = _str(b, "message_id")
        fate = _str(b, "fate")
        reason = _str(b, "reason", required=False)
        try:
            self.store.report(s.id, mid, fate, reason)
        except SendError as e:
            raise HttpError(400, str(e))
        return {}

    def _m_send(self, b, q):
        s = self._module_session(b)
        kind = b.get("kind", "message")
        return self._do_send(Party(s.id, s.name, s.harness), b, kind)

    def _m_name(self, b, q):
        s = self._module_session(b)
        ref = _str(b, "ref", required=False) or s.id
        return self._renamed(_registry_call(self.registry.rename, ref, _str(b, "name")))

    def _m_tag(self, b, q):
        s = self._module_session(b)
        ref = _str(b, "ref", required=False) or s.id
        r = _registry_call(self.registry.tag, ref, _tags(b))
        return {"name": r.name, "tags": dict(r.tags)}

    def _m_sessions(self, b, q):
        sid = q.get("session_id")
        if sid and self.registry.get(sid) is not None:
            self.registry.touch(sid)
        return self._session_list()

    def _m_end(self, b, q):
        """End a session's registration, but only the load that holds it: the end of an older load (a slow
        exit, a second `claude --resume` of the same id) is a no-op."""
        sid = _str(b, "session_id")
        load = _str(b, "load_id")
        with self._lock:
            s = self.registry.get(sid)
            if s is not None and not s.ended and s.load_id is not None and s.load_id != load:
                self.log("end of %s by load %s ignored: load %s holds it", sid, load, s.load_id)
                return {}
            _registry_call(self.registry.end, sid)
        self._ended(sid)
        return {}

    # ---- CLI routes (Unix socket) --------------------------------------

    def _status(self, b, q):
        return {
            "pid": os.getpid(),
            "version": VERSION,
            "protocol": PROTOCOL,
            "port": self.port,
            "sessions": len(self.registry.live()),
            "started": self.started_at,
            "codex": self.adapter.status(),
        }

    def _sessions(self, b, q):
        return self._session_list()

    def _send(self, b, q):
        return self._do_send(Party(None, "mailbox", "cli"), b, "message")

    def _name(self, b, q):
        return self._renamed(_registry_call(self.registry.rename, _str(b, "ref"), _str(b, "name")))

    @staticmethod
    def _renamed(s: Session) -> dict:
        return {"name": s.name, "also": s.given} if s.given else {"name": s.name}

    def _tag(self, b, q):
        r = _registry_call(self.registry.tag, _str(b, "ref"), _tags(b))
        return {"name": r.name, "tags": dict(r.tags)}

    def _hook_codex(self, b, q):
        """A Codex hook. A thread the adapter follows only gets its activity refreshed (the adapter is the source
        of truth); any other thread is an in-terminal Codex, registered as codex-hooked with its codex pid."""
        event = _str(b, "event")
        if event not in HOOK_EVENTS:
            raise HttpError(400, "event must be one of %s" % ", ".join(HOOK_EVENTS))
        tid = _str(b, "thread_id")
        cwd = _str(b, "cwd")
        pid = _pid(b)
        s = self.registry.get(tid)
        if s is not None and s.harness == "codex" and (not s.ended or event != "SessionStart"):
            if not s.ended and event in HOOK_ACTIVITY:
                self.registry.set_activity(tid, HOOK_ACTIVITY[event])
            return {"name": s.name, "harness": s.harness}
        if event == "SessionEnd":
            if s is None:
                return {}
            if not s.ended:
                _registry_call(self.registry.end, tid)
                self._ended(tid)
            return {"name": s.name, "harness": s.harness}
        s = _registry_call(self.registry.register, tid, "codex-hooked", cwd, None, None, pid)
        self.registry.set_activity(tid, HOOK_ACTIVITY[event])
        self._place(tid, b, pid)
        self.log("codex hook %s: %s is %s (pid %s)", event, tid, s.name, pid)
        return {"name": s.name, "harness": s.harness}

    def _shutdown(self, b, q):
        def later():
            time.sleep(0.1)  # let the answer go out first
            self.stop()

        threading.Thread(target=later, daemon=True).start()
        return {}

    # ---- stream ------------------------------------------------------

    def _stream(self, sid: str, query: dict, h: _Handler):
        """One stream per session, bound to its current load; a newer one replaces the older."""
        s = self.registry.get(sid)
        if s is None or s.ended:
            raise HttpError(404, "unknown session id %s; register first" % sid)
        load = query.get("load")
        if not load:
            raise HttpError(400, "stream needs ?load=<load_id>")
        if load != s.load_id:
            raise HttpError(409, "load %s is not the current load of session %s; register again" % (load, sid))
        slot = _StreamSlot(load, h.connection)
        with self._lock:
            old = self._streams.get(sid)
            self._streams[sid] = slot
        try:
            if old is not None:
                old.supersede()  # its connection is shut, so it receives nothing more
                if not old.done.wait(STREAM_SLICE * 4 + 1):
                    self.log("older stream for %s did not end in time", sid)
                self.log("older stream for %s replaced", sid)
            # items handed out but not reported (older stream, or before a restart): hand again, same ids
            for m in reversed(self.store.in_flight(sid)):
                self.store.requeue_front(m)
            h.send_response(200)
            h.send_header("Content-Type", "application/x-ndjson")
            h.send_header("Cache-Control", "no-store")
            h.send_header("Connection", "close")
            h.end_headers()
            h.close_connection = True
            self.log("stream open for %s (load %s)", sid, load)
            if not self._write(h, {"type": "ping"}):
                return None, None
            last = time.monotonic()
            while not self._stopping.is_set() and not slot.superseded.is_set():
                cur = self.registry.get(sid)
                if cur is None or cur.ended or cur.load_id != load:
                    break
                m = self.store.next(sid, min(STREAM_SLICE, self.ping_interval))
                if m is not None:
                    if slot.superseded.is_set() or not self._write(h, self._item(m)):
                        self.store.requeue_front(m)
                        self.log("stream for %s gone; message %s requeued", sid, m.id)
                        break
                    last = time.monotonic()
                    continue
                if time.monotonic() - last >= self.ping_interval:
                    if not self._write(h, {"type": "ping"}):
                        break
                    last = time.monotonic()
        finally:
            with self._lock:
                if self._streams.get(sid) is slot:
                    del self._streams[sid]
            slot.done.set()
            self.log("stream closed for %s", sid)
        return None, None

    @staticmethod
    def _item(m: Message) -> dict:
        return {
            "type": "message",
            "id": m.id,
            "kind": m.kind,
            "from": {"name": m.sender.name, "harness": m.sender.harness},
            "text": m.text,
        }

    @staticmethod
    def _write(h: _Handler, item: dict) -> bool:
        try:
            h.wfile.write((json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8"))
            h.wfile.flush()
            return True
        except (OSError, ValueError):
            return False


# ---- process entry points ---------------------------------------------------


def run(state_dir, log: bool = True, **kw) -> int:
    """Run the server in this process until stopped (signal or /shutdown). Exit status."""
    os.umask(0o077)
    got = []

    def on_signal(signum, frame):
        got.append(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)
    srv = Server(state_dir, log=log, **kw)
    try:
        srv.start()
    except AlreadyRunning as e:
        sys.stderr.write("mailbox: %s\n" % e)
        return 0
    except ServerError as e:
        sys.stderr.write("mailbox: %s\n" % e)
        return 1
    while not srv.stopped.wait(0.2):
        if got:
            srv.stop()
    if srv.reexec_pending is not None and not got:
        argv, wanted = srv.reexec_pending
        env = dict(os.environ, MAILBOX_HOME=str(srv.dir))
        env[REEXEC_WANTED_ENV] = wanted
        if srv._lock_fd is not None:
            os.set_inheritable(srv._lock_fd, True)
            env[REEXEC_LOCK_ENV] = str(srv._lock_fd)
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            os.execve(argv[0], argv, env)
        except OSError as e:
            sys.stderr.write("mailbox: re-exec through %s failed: %s\n" % (argv[0], e))
            return 1  # under launchd, KeepAlive starts it again
    return 0


def detach(state_dir, wait: float = DETACH_WAIT) -> int:
    """Start the server detached (own session, stdio to null, stderr to the log); pid of the one answering
    within `wait` seconds (ServerError if none does: it may still come up)."""
    d = Path(state_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    errfd = os.open(str(d / "daemon.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD, PKG_DIR, str(d)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errfd,
            cwd=str(Path.home()),
            start_new_session=True,
            close_fds=True,
        )
    finally:
        os.close(errfd)
    proc.wait()  # the intermediate child exits right after its fork
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        st = client.ping(d, timeout=0.5)
        if st is not None:
            return int(st["pid"])
        time.sleep(0.05)
    raise ServerError("mailbox server did not answer within %g s; see %s" % (wait, d / "daemon.log"))


if __name__ == "__main__":
    sys.exit(run(paths.state_dir(), log=True))
