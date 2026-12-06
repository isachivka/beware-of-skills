"""Codex adapter: follows the threads of the shared `codex app-server daemon` as mailbox sessions.

One connection to the control socket (WebSocket, JSON-RPC without "jsonrpc"). A reader thread routes answers
and notifications; the run loop polls thread/loaded/list and follows each thread with thread/resume; one worker
per followed thread delivers its queued messages as turns and sends the turn's answer back as the reply.

A turn is ours only when a userMessage item with our client id (`mailbox-message-<message id>`) arrives in it.
"""
import itertools
import os
import socket
import threading
import time
import traceback
from collections import OrderedDict
from typing import Callable, Dict, List, Optional

from . import VERSION, frames, ws
from .messages import Message, MessageStore, Party, SendError
from .registry import Registry, RegistryError

HARNESS = "codex"
CLIENT_PREFIX = "mailbox-message-"
CLIENT_INFO = {"name": "mailbox", "title": "Local mailbox", "version": VERSION}
ENDED = "session ended before delivery"
TURN_UNFINISHED = "the Codex turn ended without completing"
CALL_TIMEOUT = 30.0
CLOSED_QUIET = 2.0  # polls after thread/closed that may still list the thread


def default_socket_path(env=None) -> str:
    env = os.environ if env is None else env
    p = env.get("CODEX_CONTROL_SOCKET")
    if p:
        return p
    home = env.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    return os.path.join(home, "app-server-control", "app-server-control.sock")


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class Lost(Exception):
    """The connection is gone. sent: the request may have reached the daemon."""

    def __init__(self, sent: bool):
        super().__init__("connection to codex lost")
        self.sent = sent


class _Conn(object):
    """One initialized connection: calls, notifications, a reader thread."""

    def __init__(self, sock: ws.WS, on_note: Callable, on_lost: Callable, log):
        self.ws = sock
        self._on_note = on_note
        self._on_lost = on_lost
        self._log = log
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiting: Dict[int, list] = {}  # id -> [Event, message or None]
        self.alive = True
        self._reader = threading.Thread(target=self._read, daemon=True)

    def start(self) -> None:
        self._reader.start()

    def call(self, method: str, params: dict, timeout: float = CALL_TIMEOUT):
        rid = next(self._ids)
        slot = [threading.Event(), None]
        with self._lock:
            if not self.alive:
                raise Lost(False)
            self._waiting[rid] = slot
        try:
            self.ws.send_json({"id": rid, "method": method, "params": params})
        except ws.WSError:
            with self._lock:
                self._waiting.pop(rid, None)
            self.close()
            raise Lost(False)
        if not slot[0].wait(timeout):
            with self._lock:
                self._waiting.pop(rid, None)
            self._log("codex: %s got no answer in %.0f s; reconnecting", method, timeout)
            self.close()
            raise Lost(True)
        msg = slot[1]
        if msg is None:
            raise Lost(True)
        err = msg.get("error")
        if err is not None:
            raise RpcError(err.get("code"), str(err.get("message") or "error"))
        return msg.get("result") or {}

    def notify(self, method: str) -> None:
        try:
            self.ws.send_json({"method": method})
        except ws.WSError:
            self.close()
            raise Lost(False)

    def _read(self) -> None:
        try:
            while True:
                msg = self.ws.recv_json(None)
                if not isinstance(msg, dict):
                    continue
                method = msg.get("method")
                if method is None:
                    with self._lock:
                        slot = self._waiting.pop(msg.get("id"), None)
                    if slot is not None:
                        slot[1] = msg
                        slot[0].set()
                elif "id" in msg:  # a request from the daemon: none is supported
                    self.ws.send_json({"id": msg["id"], "error": {"code": -32601, "message": "not supported by mailbox"}})
                else:
                    try:
                        self._on_note(method, msg.get("params") or {})
                    except Exception:
                        self._log("codex: notification %s failed:\n%s", method, traceback.format_exc())
        except (ws.WSError, OSError, ValueError):
            pass
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            was, self.alive = self.alive, False
            waiting, self._waiting = self._waiting, {}
        for slot in waiting.values():
            slot[0].set()
        if was:
            self.ws.close()
            self._on_lost(self)


class _Turn(object):
    def __init__(self):
        self.users: List[tuple] = []  # (item id, clientId)
        self.agents: "OrderedDict[str, tuple]" = OrderedDict()  # item id -> (phase, text)
        self.done = False

    def answer(self) -> str:
        for phase, text in reversed(list(self.agents.values())):
            if phase != "commentary":
                return text if text and text.strip() else frames.EMPTY_ANSWER
        return frames.EMPTY_ANSWER


class _Delivery(object):
    def __init__(self, msg: Message):
        self.msg = msg
        self.cid = CLIENT_PREFIX + msg.id
        self.turn_id: Optional[str] = None
        self.taken = False
        self.done = False
        self.answered = False
        self.detached = False  # its turn outlived turn_timeout: the worker moved on, the notification path replies
        self.uncertain = False  # turn/start or turn/steer may have reached codex: a resume with turns decides
        self.lost = False  # uncertain, and the thread's history shows codex never got it: deliver again
        self.recovered = False  # rebuilt from the store's record after a restart


class _Thread(object):
    def __init__(self, tid: str, now: float):
        self.id = tid
        self.followed = False  # registered as a session
        self.subscribed = False
        self.leaving = False  # thread/unsubscribe in flight: no delivery starts meanwhile
        self.need_resume = True
        self.next_try = 0.0
        self.attempts = 0
        self.busy = False
        self.activity = "idle"
        self.turn_id: Optional[str] = None  # the running turn, when known
        self.name: Optional[str] = None
        self.last_active = now
        self.delivering = False
        self.turns: Dict[str, _Turn] = {}
        self.deliveries: Dict[str, _Delivery] = {}  # client id -> delivery
        self.gone = False


class CodexAdapter(object):
    def __init__(
        self,
        registry: Registry,
        store: MessageStore,
        socket_path: Optional[str] = None,
        log: Optional[Callable] = None,
        on_end: Optional[Callable[[str], None]] = None,
        poll: float = 5.0,
        fast_polls: int = 6,
        slow_retry: float = 30.0,
        free_after: float = 30.0,
        turn_timeout: float = 900.0,
        retries: int = 5,
        retry_delay: float = 3.0,
        backoff=(1.0, 30.0),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.reg = registry
        self.store = store
        self.socket_path = socket_path or default_socket_path()
        self.log = log or (lambda *a: None)
        self.on_end = on_end or (lambda tid: store.drop_for(tid, ENDED))
        self.poll = poll
        self.fast_polls = fast_polls
        self.slow_retry = slow_retry
        self.free_after = free_after
        self.turn_timeout = turn_timeout
        self.retries = retries
        self.retry_delay = retry_delay
        self.backoff = backoff
        self.clock = clock
        self._cond = threading.Condition()
        self._threads: Dict[str, _Thread] = {}
        self._closed: Dict[str, float] = {}  # thread id -> when thread/closed arrived
        self._conn: Optional[_Conn] = None
        self._kick = threading.Event()
        self._stopped = threading.Event()
        self._workers: List[threading.Thread] = []
        self._late: List[tuple] = []  # (thread, delivery) of detached deliveries whose turn ended: reply outside the lock
        self._swept = False  # records of threads no longer loaded handled (first poll after start)

    # ---- public --------------------------------------------------------

    def run(self) -> None:
        delay = self.backoff[0]
        failing = False
        while not self._stopped.is_set():
            try:
                conn = self._open()
            except (OSError, ws.WSError, socket.timeout, RpcError, Lost) as e:
                if not failing:
                    self.log("codex: cannot connect to %s: %s; retrying", self.socket_path, e)
                    failing = True
                self._stopped.wait(delay)
                delay = min(delay * 2, self.backoff[1])
                continue
            failing = False
            delay = self.backoff[0]
            with self._cond:
                if self._stopped.is_set():
                    conn.close()
                    break
                self._conn = conn
                for ts in self._threads.values():
                    ts.need_resume, ts.next_try = True, 0.0
                self._cond.notify_all()
            self.log("codex: connected to %s", self.socket_path)
            self._kick.set()
            while not self._stopped.is_set() and conn.alive:
                self._kick.wait(self.poll)
                self._kick.clear()
                if self._stopped.is_set() or not conn.alive:
                    break
                try:
                    self._poll(conn)
                except Lost:
                    break
                except RpcError as e:
                    self.log("codex: poll failed: %s", e.message)
                except Exception:
                    self.log("codex: poll failed:\n%s", traceback.format_exc())
            conn.close()
            if not self._stopped.is_set():
                self.log("codex: connection lost; reconnecting")
                self._stopped.wait(self.backoff[0])

    def stop(self) -> None:
        self._stopped.set()
        self._kick.set()
        with self._cond:
            conn = self._conn
            self._cond.notify_all()
        if conn is not None:
            conn.close()
        self.store.wake()
        me = threading.current_thread()
        for w in list(self._workers):  # they put back what they hold before we return
            if w is not me:
                w.join(5)

    def status(self) -> dict:
        """For /status and doctor: the control socket, whether we hold a connection, how many threads we follow."""
        with self._cond:
            followed = sum(1 for ts in self._threads.values() if ts.followed)
            connected = self._current() is not None
        return {"socket": self.socket_path, "connected": connected, "followed": followed}

    def mark_answered(self, thread_id: str, message_id: str) -> bool:
        """The agent answered this message itself (MCP send): nothing goes back at turn end."""
        with self._cond:
            ts = self._threads.get(thread_id)
            d = ts.deliveries.get(CLIENT_PREFIX + message_id) if ts else None
            if d is None:
                return False
            d.answered = True
            return True

    def awaiting_reply(self, thread_id: str) -> List[Message]:
        """Messages handed to this thread (turn/start or turn/steer sent) whose turn has not ended yet."""
        with self._cond:
            ts = self._threads.get(thread_id)
            if ts is None:
                return []
            return [d.msg for d in ts.deliveries.values() if not d.done]

    # ---- connection ----------------------------------------------------

    def _open(self) -> _Conn:
        sock = ws.connect_unix(self.socket_path, timeout=10)
        conn = _Conn(sock, self._on_note, self._on_lost, self.log)
        conn.start()
        try:
            conn.call("initialize", {"clientInfo": CLIENT_INFO, "capabilities": None}, timeout=10)
            conn.notify("initialized")
        except BaseException:
            conn.close()
            raise
        return conn

    def _on_lost(self, conn: _Conn) -> None:
        with self._cond:
            if self._conn is conn:
                self._conn = None
                for ts in self._threads.values():
                    ts.subscribed = False
                    ts.need_resume, ts.next_try = True, 0.0
            self._cond.notify_all()
        self._kick.set()

    def _current(self) -> Optional[_Conn]:
        c = self._conn
        return c if c is not None and c.alive else None

    # ---- polling and following -----------------------------------------

    def _list(self, conn: _Conn) -> List[str]:
        ids, cursor = [], None
        while True:
            params = {} if cursor is None else {"cursor": cursor}
            r = conn.call("thread/loaded/list", params)
            ids.extend(x for x in r.get("data") or [] if isinstance(x, str))
            cursor = r.get("nextCursor")
            if not cursor:
                return ids

    def _poll(self, conn: _Conn) -> None:
        started = self.clock()
        listed = set(self._list(conn))
        self._sweep(listed)
        now = self.clock()
        ends, due, unsub, touch, dropped = [], [], [], [], []
        with self._cond:
            for tid in list(self._closed):
                if now - self._closed[tid] > max(CLOSED_QUIET * self.poll, 0.2):
                    del self._closed[tid]
            for tid in listed:
                if tid not in self._threads and tid not in self._closed:
                    self._threads[tid] = _Thread(tid, now)
            for ts in list(self._threads.values()):
                if ts.id not in listed:
                    if ts.followed:
                        ends.append(ts)
                    elif ts.last_active < started:
                        del self._threads[ts.id]
                        if any(d.recovered for d in ts.deliveries.values()):
                            dropped.append(ts.id)  # never followed again after a restart: settle its records
                    continue
                if ts.followed:
                    touch.append(ts.id)
                if (not ts.followed or ts.need_resume) and ts.next_try <= now:
                    due.append(ts)
                elif self._free(ts, now):
                    unsub.append(ts)
        for ts in ends:
            self._end(ts.id, "no longer loaded")
        for tid in dropped:
            self._settle_gone(tid)
        for tid in touch:
            try:
                self.reg.touch(tid)
            except RegistryError:
                pass
        for ts in due:
            self._follow(conn, ts)
        for ts in unsub:
            with self._cond:  # decided and marked under the lock a delivery takes to start
                if not self._free(ts, self.clock()):
                    continue
                ts.leaving, ts.subscribed = True, False
            try:
                r = conn.call("thread/unsubscribe", {"threadId": ts.id})
                self.log("codex: left %s (%s)", ts.id, r.get("status"))
            finally:
                with self._cond:
                    ts.leaving = False
                    ts.turn_id = None
                    ts.turns.clear()  # no turn notifications reach us now; no delivery started meanwhile
                    self._cond.notify_all()

    def _free(self, ts: _Thread, now: float) -> bool:
        """Nothing of ours on the thread for free_after: we may leave it. Called under the lock."""
        return (
            ts.followed
            and ts.subscribed
            and not ts.leaving
            and not ts.gone
            and not ts.busy
            and not ts.delivering
            and not ts.deliveries
            and now - ts.last_active >= self.free_after
            and self.store.pending(ts.id) == 0
        )

    def _resume(self, conn: _Conn, ts: _Thread, with_turns: bool = False) -> dict:
        """thread/resume (subscribes); updates the thread's state from the answer."""
        r = conn.call("thread/resume", {"threadId": ts.id, "excludeTurns": not with_turns})
        th = r.get("thread") or {}
        late = []
        with self._cond:
            ts.subscribed = True
            ts.need_resume = False
            ts.attempts = 0
            ts.last_active = self.clock()
            self._set_status(ts, th.get("status"))
            for turn in th.get("turns") or []:
                tid = turn.get("id")
                items = turn.get("items") or []
                running = turn.get("status") == "inProgress"
                if running:
                    ts.turn_id = tid
                cids = set(
                    it.get("clientId") for it in items if isinstance(it, dict) and it.get("type") == "userMessage"
                )
                ours = [d for d in ts.deliveries.values() if not d.done and (d.turn_id == tid or d.cid in cids)]
                if not ours:
                    continue
                self._ingest_items(ts, tid, items)  # our client id in it: taken (also after a restart)
                if not running:  # it ended while we were not connected
                    late.append(tid)
            if with_turns:
                for d in ts.deliveries.values():
                    if d.uncertain and not d.taken:
                        d.lost = True  # the history has no item with our client id: codex never got it
            for tid in late:
                self._turn_done(ts, tid)
            self._cond.notify_all()
        self._flush_late()
        return r

    def _follow(self, conn: _Conn, ts: _Thread) -> None:
        if not ts.followed:
            self._recover(ts)  # adds records not rebuilt yet; earlier ones stay until a resume settles them
        with self._cond:
            # every recovered delivery still unsettled, also those left by a failed earlier resume; taken before
            # the resume, which may answer and forget one whose turn already ended
            unsettled = [d for d in ts.deliveries.values() if d.recovered and d.uncertain]
            with_turns = any(
                not d.done and (d.taken or d.turn_id or d.uncertain) for d in ts.deliveries.values()
            )
        try:
            r = self._resume(conn, ts, with_turns)
        except RpcError as e:
            with self._cond:
                ts.attempts += 1
                ts.next_try = self.clock() + (self.poll if ts.attempts < self.fast_polls else self.slow_retry)
            if ts.attempts == 1:
                self.log("codex: cannot follow %s yet: %s", ts.id, e.message)
            return
        self._settle_recovered(ts, unsettled)
        th = r.get("thread") or {}
        cwd = r.get("cwd") or th.get("cwd") or ""
        name = th.get("name")
        with self._cond:
            if ts.gone or self._threads.get(ts.id) is not ts:
                return
            first = not ts.followed
            retitle = bool(name) and name != ts.name
            if name:
                ts.name = name
        # registry calls outside our lock: register may run git
        if first:
            s = self.reg.register(ts.id, HARNESS, cwd, title=name or None)
            self.log("codex: following %s as %s", ts.id, s.name)
        else:
            self.reg.register(ts.id, HARNESS, cwd)
            if retitle:
                self.reg.set_title(ts.id, name)
        with self._cond:
            gone = ts.gone
            if not gone:
                ts.followed = True
                self._push_activity(ts)
        if gone:  # thread/closed arrived while we registered it
            if first:
                self.reg.end(ts.id)
                self.on_end(ts.id)
            return
        if first:
            w = threading.Thread(target=self._worker, args=(ts,), daemon=True)
            with self._cond:
                self._workers = [x for x in self._workers if x.is_alive()] + [w]
                w.start()  # under the lock: stop() never joins a thread not yet started

    def _recover(self, ts: _Thread) -> List[_Delivery]:
        """Deliveries a previous server left in flight on this thread (persisted records), as detached
        deliveries: the resume with turns that follows decides whether codex got them."""
        out = []
        recs = self.store.tracked_deliveries(ts.id)
        with self._cond:
            for rec in recs:
                try:
                    m = Message.from_json(rec["message"])
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                d = _Delivery(m)
                if d.cid in ts.deliveries:
                    continue
                d.turn_id = rec.get("turn_id")
                d.taken = rec.get("state") == "taken"
                d.uncertain = not d.taken
                d.detached = d.recovered = True
                ts.deliveries[d.cid] = d
                out.append(d)
        for d in out:
            self.log("codex: recovering delivery of %s to %s (%s)", d.msg.id, ts.id, "taken" if d.taken else "intent-sent")
        return out

    def _settle_recovered(self, ts: _Thread, recovered: List[_Delivery]) -> None:
        """After the resume with turns: a recovered intent-sent delivery codex got is taken (its turn watched);
        one codex never got goes back to the front of the queue."""
        for d in recovered:
            with self._cond:
                lost, taken, uncertain = d.lost, d.taken, d.uncertain
                kept = ts.deliveries.get(d.cid) is d
                if lost and kept:
                    del ts.deliveries[d.cid]
            if lost:
                self.store.requeue_front(d.msg)
                self.store.untrack_delivery(ts.id, d.msg.id)
                self.log("codex: message %s never reached %s; queued again", d.msg.id, ts.id)
            elif taken and uncertain:
                d.uncertain = False
                self.store.report(ts.id, d.msg.id, "taken")
                if kept:
                    self.store.track_delivery(ts.id, d.msg, d.cid, "taken", d.turn_id)
                self.log("codex: message %s was taken by %s before the restart", d.msg.id, ts.id)

    def _sweep(self, listed: set) -> None:
        """Once after start: records of threads codex no longer has loaded are settled with a notice."""
        if self._swept:
            return
        self._swept = True
        for sid in self.store.tracked_deliveries():
            if sid not in listed:
                self._settle_gone(sid)

    def _settle_gone(self, sid: str) -> None:
        """The persisted records of a thread codex no longer has: the senders are told."""
        for rec in self.store.tracked_deliveries(sid):
            try:
                m = Message.from_json(rec["message"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            self.store.untrack_delivery(sid, m.id)
            if rec.get("state") == "taken":
                self.store.notify_undelivered(m, TURN_UNFINISHED)
            else:
                self.store.report(sid, m.id, "refused", ENDED)

    def _end(self, tid: str, why: str) -> None:
        with self._cond:
            ts = self._threads.pop(tid, None)
            if ts is None:
                return
            ts.gone = True
            self._closed[tid] = self.clock()
            followed = ts.followed
            orphans = [d for d in ts.deliveries.values() if d.detached and not d.done]
            for d in orphans:
                ts.deliveries.pop(d.cid, None)
            self._cond.notify_all()
        for d in orphans:
            self.log("codex: turn for message %s on %s never completed: %s", d.msg.id, tid, why)
            if d.taken:
                self.store.notify_undelivered(d.msg, TURN_UNFINISHED)
        if followed:
            try:
                self.reg.end(tid)
            except RegistryError:
                pass
            self.on_end(tid)
            self.log("codex: %s ended (%s)", tid, why)

    # ---- notifications (reader thread: never blocks on calls) -----------

    def _thread_for(self, tid) -> Optional[_Thread]:
        if not isinstance(tid, str):
            return None
        ts = self._threads.get(tid)
        if ts is None and tid not in self._closed:
            ts = self._threads[tid] = _Thread(tid, self.clock())
        return ts

    def _on_note(self, method: str, p: dict) -> None:
        end = None
        with self._cond:
            if method == "thread/started":
                ts = self._thread_for((p.get("thread") or {}).get("id"))
                if ts is not None and not ts.followed:
                    ts.next_try = 0.0
                    self._kick.set()
            elif method == "thread/status/changed":
                ts = self._thread_for(p.get("threadId"))
                if ts is not None:
                    self._set_status(ts, p.get("status"))
                    self._push_activity(ts)
                    if not ts.followed:
                        ts.next_try = 0.0
                        self._kick.set()
            elif method == "thread/closed":
                end = p.get("threadId")
            elif method == "thread/name/updated":
                ts = self._threads.get(p.get("threadId"))
                name = p.get("threadName")
                if ts is not None and isinstance(name, str) and name and name != ts.name:
                    ts.name = name
                    if ts.followed:
                        try:
                            self.reg.set_title(ts.id, name)
                        except RegistryError:
                            pass
            elif method == "turn/started":
                ts = self._threads.get(p.get("threadId"))
                turn = p.get("turn") or {}
                if ts is not None and turn.get("id"):
                    ts.turn_id = turn["id"]
                    ts.turns.setdefault(turn["id"], _Turn())
                    ts.busy = True
                    ts.last_active = self.clock()
                    if ts.activity == "idle":
                        ts.activity = "running"
                        self._push_activity(ts)
            elif method == "turn/completed":
                ts = self._threads.get(p.get("threadId"))
                turn = p.get("turn") or {}
                if ts is not None and turn.get("id"):
                    self._ingest_items(ts, turn["id"], turn.get("items") or [])
                    if ts.turn_id in (None, turn["id"]):
                        ts.turn_id = None
                        ts.busy = False
                    ts.last_active = self.clock()
                    self._turn_done(ts, turn["id"])
            elif method in ("item/started", "item/completed"):
                ts = self._threads.get(p.get("threadId"))
                if ts is not None and p.get("turnId") and isinstance(p.get("item"), dict):
                    self._ingest_items(ts, p["turnId"], [p["item"]], started=method == "item/started")
            self._cond.notify_all()
        self._flush_late()
        if end is not None:
            self._end(end, "thread/closed")

    def _set_status(self, ts: _Thread, st) -> None:
        if not isinstance(st, dict):
            return
        typ = st.get("type")
        ts.busy = typ == "active"
        if ts.busy:
            ts.activity = "waiting" if st.get("activeFlags") else "running"
        else:
            ts.activity = "idle"
            ts.turn_id = None
        ts.last_active = self.clock()

    def _push_activity(self, ts: _Thread) -> None:
        if ts.followed:
            try:
                self.reg.set_activity(ts.id, ts.activity)
            except RegistryError:
                pass

    def _ingest_items(self, ts: _Thread, turn_id: str, items, started: bool = False) -> None:
        turn = ts.turns.get(turn_id)
        if turn is None:
            turn = ts.turns[turn_id] = _Turn()
        for item in items:
            if not isinstance(item, dict):
                continue
            typ, iid = item.get("type"), item.get("id")
            if typ == "userMessage":
                cid = item.get("clientId")
                if all(u[0] != iid for u in turn.users):
                    turn.users.append((iid, cid))
                d = ts.deliveries.get(cid) if isinstance(cid, str) else None
                if d is not None:
                    d.turn_id = turn_id
                    d.taken = True
            elif typ == "agentMessage" and iid is not None:
                if started:
                    turn.agents.setdefault(iid, (item.get("phase"), item.get("text") or ""))
                else:
                    turn.agents[iid] = (item.get("phase"), item.get("text") or "")

    def _turn_done(self, ts: _Thread, turn_id: str) -> None:
        turn = ts.turns.get(turn_id)
        if turn is not None:
            turn.done = True
        mine = False
        for d in ts.deliveries.values():
            if d.turn_id == turn_id:
                if d.detached and not d.done:
                    self._late.append((ts, d))
                d.done = True
                mine = True
        if not mine:
            ts.turns.pop(turn_id, None)

    # ---- delivery ------------------------------------------------------

    def _worker(self, ts: _Thread) -> None:
        while not self._stopped.is_set() and not ts.gone:
            m = self.store.next(ts.id, 0.5, cancelled=lambda: self._stopped.is_set() or ts.gone)
            if m is None:
                continue
            if ts.gone:
                return
            if self._stopped.is_set():
                self.store.requeue_front(m)
                return
            with self._cond:
                ts.delivering = True
            try:
                self._deliver(ts, m)
            except Exception:
                self.log("codex: delivery of %s to %s failed:\n%s", m.id, ts.id, traceback.format_exc())
            finally:
                with self._cond:
                    ts.delivering = False
                    ts.last_active = self.clock()

    def _input(self, m: Message) -> list:
        shown = m.sender.name
        text = frames.frame_reply(shown, m.text) if m.kind == "reply" else frames.frame_message(shown, m.text)
        return [{"type": "text", "text": text, "text_elements": []}]

    def _wait_ready(self, ts: _Thread, overtake: bool = False):
        """(connection, None) once connected and the thread is free to take a turn; (None, None) when
        stopped or gone. With overtake, (connection, message) for a queued `now` message while a turn
        that is not ours runs: it steers that turn ahead of the message we hold."""
        with self._cond:
            while True:
                if self._stopped.is_set() or ts.gone:
                    return None, None
                conn = self._current()
                if conn is not None and not ts.leaving:
                    if not ts.busy:
                        return conn, None
                    if overtake:
                        n = self.store.take_now(ts.id)
                        if n is not None:
                            return conn, n
                self._cond.wait(0.5)

    def _refuse(self, ts: _Thread, m: Message, reason: str) -> None:
        self.store.report(ts.id, m.id, "refused", reason)
        self.log("codex: message %s to %s refused: %s", m.id, ts.id, reason)

    def _deliver(self, ts: _Thread, m: Message) -> None:
        d = _Delivery(m)
        # the worker holds no turn of ours now, so a running turn is someone else's: steer into it
        if m.now and self._steer(ts, d):
            self._await(ts, d)
            return
        errors = 0
        while True:
            conn, now_msg = self._wait_ready(ts, overtake=True)
            if now_msg is not None:
                self._overtake(ts, now_msg)
                continue
            if conn is None:
                if not ts.gone:
                    self.store.requeue_front(m)
                return
            started = False
            try:
                with self._cond:
                    need = not ts.subscribed
                if need:
                    self._resume(conn, ts)
                    continue  # readiness is checked again
                with self._cond:
                    if ts.leaving or not ts.subscribed or ts.busy:
                        continue
                    ts.deliveries[d.cid] = d
                self.store.track_delivery(ts.id, m, d.cid, "intent-sent")  # before codex can see it
                started = True
                r = conn.call("turn/start", {"threadId": ts.id, "input": self._input(m), "clientUserMessageId": d.cid})
                with self._cond:
                    if d.turn_id is None:
                        d.turn_id = (r.get("turn") or {}).get("id")
                break
            except RpcError as e:
                with self._cond:
                    ts.deliveries.pop(d.cid, None)
                self.store.untrack_delivery(ts.id, m.id)
                errors += 1
                if errors > self.retries:
                    self._refuse(ts, m, "codex did not take the message: %s" % e.message)
                    return
                self.log("codex: delivery of %s to %s failed (%s); retrying", m.id, ts.id, e.message)
                if self._stopped.wait(self.retry_delay):
                    self.store.requeue_front(m)
                    return
            except Lost as e:
                if started and e.sent:
                    # it may have reached codex: the resume with turns after the reconnect (or after a restart,
                    # from the persisted record) finds our client id in the thread's history, or not
                    with self._cond:
                        if not d.taken:
                            d.uncertain = True
                    break
                with self._cond:
                    taken = d.taken
                    if not taken:
                        ts.deliveries.pop(d.cid, None)
                if taken:
                    break
                if started:
                    self.store.untrack_delivery(ts.id, m.id)
                # nothing of ours reached codex: wait for the reconnect and try again
        self._await(ts, d)

    def _overtake(self, ts: _Thread, n: Message) -> None:
        """A `now` message steers the running turn ahead of the message the worker holds."""
        d = _Delivery(n)
        if self._steer(ts, d):
            self._await(ts, d)
            return
        n.now = False  # could not steer: it goes next as a normal turn
        self.store.requeue_front(n)

    def _steer(self, ts: _Thread, d: _Delivery) -> bool:
        """turn/steer into the running turn. False: deliver normally."""
        conn = self._current()
        if conn is None:
            return False
        with self._cond:
            if not ts.busy or ts.leaving:
                return False
            known = ts.subscribed and ts.turn_id is not None
        steered = False
        try:
            if not known:
                self._resume(conn, ts, with_turns=True)
            with self._cond:
                turn_id = ts.turn_id
                if not ts.busy or ts.leaving or turn_id is None:
                    return False
                ts.deliveries[d.cid] = d
            self.store.track_delivery(ts.id, d.msg, d.cid, "intent-sent")
            params = {
                "threadId": ts.id,
                "input": self._input(d.msg),
                "clientUserMessageId": d.cid,
                "expectedTurnId": turn_id,
            }
            steered = True
            r = conn.call("turn/steer", params)
        except (RpcError, Lost) as e:
            with self._cond:
                if d.taken:
                    return True
                if isinstance(e, Lost) and e.sent and steered:
                    d.uncertain = True  # the resume with turns after the reconnect decides; _await waits for it
                    return True
                ts.deliveries.pop(d.cid, None)
            if steered:
                self.store.untrack_delivery(ts.id, d.msg.id)
            self.log("codex: cannot steer %s (%s); delivering normally", ts.id, getattr(e, "message", e))
            return False
        with self._cond:
            if d.turn_id is None and r.get("turnId"):
                d.turn_id = r["turnId"]
        return True

    def _await(self, ts: _Thread, d: _Delivery) -> None:
        m = d.msg
        if m.state == "refused":
            return
        deadline = self.clock() + self.turn_timeout
        try:
            with self._cond:
                while not d.taken and not d.done and not d.lost and not ts.gone and not self._stopped.is_set():
                    left = deadline - self.clock()
                    if left <= 0:
                        break
                    self._cond.wait(min(left, 0.5))
                taken, lost = d.taken, d.lost
            if not taken:
                if lost:
                    self.store.requeue_front(m)
                    self.log("codex: message %s never reached %s; queued again", m.id, ts.id)
                elif self._stopped.is_set():
                    pass  # kept: at-session and its record; the next server settles it from the thread's history
                elif not ts.gone:
                    self._refuse(ts, m, "codex did not confirm the delivery")
                return
            d.uncertain = False
            self.store.report(ts.id, m.id, "taken")
            self.store.track_delivery(ts.id, m, d.cid, "taken", d.turn_id)
            self.log("codex: message %s taken by %s", m.id, ts.id)
            with self._cond:
                while not d.done and not ts.gone and not self._stopped.is_set():
                    left = deadline - self.clock()
                    if left <= 0:
                        break
                    self._cond.wait(min(left, 0.5))
                done, gone = d.done, ts.gone
                if not done and not gone and not self._stopped.is_set():
                    # a long turn: free the worker for the next item; the turn's end still sends the reply
                    d.detached = True
                    self.log("codex: turn for message %s on %s still running after %.0f s; replying when it ends",
                             m.id, ts.id, self.turn_timeout)
                    return
            if not done:
                if gone:
                    self.store.notify_undelivered(m, TURN_UNFINISHED)
                return
            self._answer(ts, d)
        finally:
            if not d.detached:
                self._forget(ts, d)

    def _answer(self, ts: _Thread, d: _Delivery) -> None:
        """The reply for a delivery whose turn ended."""
        with self._cond:
            turn = ts.turns.get(d.turn_id) or _Turn()
            merged = any(u[1] != d.cid for u in turn.users)
            text = frames.MERGED_NOTICE if merged else turn.answer()
            answered = d.answered
        self._reply(ts, d.msg, text, answered)

    def _forget(self, ts: _Thread, d: _Delivery) -> None:
        if not (self._stopped.is_set() and not d.done):  # stopping: the record stays for the next server
            self.store.untrack_delivery(ts.id, d.msg.id)
        with self._cond:
            ts.deliveries.pop(d.cid, None)
            if d.turn_id is not None and not any(x.turn_id == d.turn_id for x in ts.deliveries.values()):
                t = ts.turns.get(d.turn_id)
                if t is not None and t.done:
                    del ts.turns[d.turn_id]

    def _flush_late(self) -> None:
        """Reply for detached deliveries whose turn has ended (never under the lock)."""
        while True:
            with self._cond:
                if not self._late:
                    return
                ts, d = self._late.pop(0)
            try:
                self._answer(ts, d)
            finally:
                self._forget(ts, d)

    def _reply(self, ts: _Thread, m: Message, text: str, answered: bool) -> None:
        if m.kind == "reply" or m.sender.id is None or answered:
            return
        s = self.reg.get(ts.id)
        me = Party(ts.id, s.name if s is not None else ts.id, HARNESS)
        try:
            r = self.store.queue_reply(me, m.sender.id, text)
            self.log("codex: reply %s from %s to %s", r.id, ts.id, m.sender.name)
        except SendError as e:
            self.log("codex: reply to %s from %s not sent: %s", m.sender.name, ts.id, e)
