"""A fake Codex app-server control socket for tests: WebSocket over a Unix socket, JSON-RPC without "jsonrpc".

Mirrors codex app-server v2 shapes (codex-cli 0.172.0 schema, daemon 0.174.0) for what the mailbox uses:
initialize/initialized, thread/loaded/list, thread/resume, thread/unsubscribe, turn/start, turn/steer and
the notifications thread/started, thread/status/changed, thread/closed, thread/name/updated, turn/started,
turn/completed, item/started, item/completed, item/agentMessage/delta.

Routing: thread/started, thread/status/changed, thread/closed and thread/name/updated go to every
initialized connection; turn/* and item/* only to connections subscribed to the thread (by thread/resume).
turn/start and turn/steer do not subscribe (strict: the adapter must resume first).

Tests drive it: create_thread, start_turn (a prompt typed in the terminal), agent_message, complete_turn,
set_name, set_waiting, close_thread, drop_connections, fail_next, ping; on_turn_start runs after our
turn/start is answered. Every request and notification received is kept in `requests`.
"""
import itertools
import json
import os
import socket
import struct
import threading
import time
import uuid

from localmail import ws

USER_AGENT = "codex-fake/0.172.0 (fake) mailbox-tests"
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601


def _now():
    return int(time.time())


class Conn(object):
    """Server side of one WebSocket connection."""

    def __init__(self, fake, sock):
        self.fake = fake
        self.sock = sock
        self.buf = b""
        self.lock = threading.Lock()
        self.initialized = False  # answered initialize
        self.ready = False  # sent initialized
        self.client_info = None
        self.subscribed = set()
        self.alive = True
        self.pongs = []

    def send_raw(self, data: bytes) -> None:
        with self.lock:
            if not self.alive:
                return
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False

    def send_json(self, obj) -> None:
        self.send_raw(ws.encode_frame(ws.OP_TEXT, json.dumps(obj).encode("utf-8"), mask=False))

    def send_fragmented(self, obj, pieces=3) -> None:
        data = json.dumps(obj).encode("utf-8")
        step = max(1, len(data) // pieces)
        chunks = [data[i:i + step] for i in range(0, len(data), step)]
        out = b""
        for i, c in enumerate(chunks):
            op = ws.OP_TEXT if i == 0 else ws.OP_CONT
            out += ws.encode_frame(op, c, mask=False, fin=(i == len(chunks) - 1))
        self.send_raw(out)

    def drop(self) -> None:
        with self.lock:
            self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def handshake(self) -> bool:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                return False
            data += chunk
        head, _, self.buf = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {}
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
        self.fake.handshakes.append({"request_line": lines[0], "headers": headers})
        key = headers.get("sec-websocket-key", "")
        accept = self.fake.accept_override or ws.accept_for(key)
        status = self.fake.handshake_status
        resp = (
            "HTTP/1.1 %s\r\nconnection: Upgrade\r\nupgrade: websocket\r\n"
            "sec-websocket-accept: %s\r\n"
            "x-codex-websocket-max-unfragmented-message-bytes: 16777216\r\n\r\n" % (status, accept)
        )
        self.sock.sendall(resp.encode("latin-1"))
        return status.startswith("101")

    def serve(self) -> None:
        try:
            if not self.handshake():
                self.drop()
                return
            frag = []
            while self.alive:
                fr = ws.parse_frame(self.buf)
                if fr is None:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        break
                    self.buf += chunk
                    continue
                fin, rsv, op, masked, payload, used = fr
                self.buf = self.buf[used:]
                if not masked:
                    self.fake.protocol_errors.append("unmasked client frame")
                    self.send_raw(ws.encode_frame(ws.OP_CLOSE, struct.pack("!H", 1002), mask=False))
                    break
                if op == ws.OP_PING:
                    self.send_raw(ws.encode_frame(ws.OP_PONG, payload, mask=False))
                    continue
                if op == ws.OP_PONG:
                    self.pongs.append(payload)
                    continue
                if op == ws.OP_CLOSE:
                    self.fake.client_closes.append(payload)
                    self.send_raw(ws.encode_frame(ws.OP_CLOSE, payload[:2], mask=False))
                    break
                frag.append(payload)
                if not fin:
                    continue
                data, frag = b"".join(frag), []
                try:
                    msg = json.loads(data.decode("utf-8"))
                except ValueError as e:
                    self.fake.protocol_errors.append("bad JSON from client: %s" % e)
                    continue
                self.fake._handle(self, msg)
        except OSError:
            pass
        finally:
            self.drop()
            self.fake._gone(self)


class FakeThread(object):
    def __init__(self, tid, cwd, name, history, held=True):
        self.id = tid
        self.held = held  # another client (the terminal) keeps it loaded
        self.cwd = cwd
        self.name = name
        self.history = history
        self.loaded = True
        self.status = {"type": "idle"}
        self.turns = []  # finished turns (dicts)
        self.turn = None  # running turn dict
        self.created = _now()

    def wire(self, with_turns=False):
        return {
            "id": self.id,
            "sessionId": self.id,
            "forkedFromId": None,
            "parentThreadId": None,
            "preview": "",
            "ephemeral": False,
            "section": None,
            "sectionEnteredAt": None,
            "projectId": None,
            "historyMode": "legacy",
            "modelProvider": "openai",
            "model": "gpt-fake",
            "reasoningEffort": None,
            "createdAt": self.created,
            "updatedAt": _now(),
            "recencyAt": None,
            "status": dict(self.status),
            "path": None,
            "cwd": self.cwd,
            "cliVersion": "0.172.0",
            "originator": "codex_cli_rs",
            "source": "cli",
            "threadSource": None,
            "agentNickname": None,
            "agentRole": None,
            "gitInfo": None,
            "name": self.name,
            "turns": [dict(t) for t in self.turns] if with_turns else [],
        }


def _turn(turn_id, status="inProgress", items=None):
    return {
        "id": turn_id,
        "rootTurnId": turn_id,
        "items": items or [],
        "itemsView": "notLoaded",
        "status": status,
        "error": None,
        "startedAt": _now(),
        "completedAt": None,
        "durationMs": None,
    }


class FakeCodex(object):
    def __init__(self, sock_path):
        self.sock_path = str(sock_path)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.threads = {}
        self.conns = []
        self.requests = []  # every message a client sent (requests and notifications)
        self.handshakes = []
        self.client_closes = []
        self.protocol_errors = []
        self.on_turn_start = None  # fn(thread_id, turn_id, params) after our turn/start is answered
        self.accept_override = None  # wrong Sec-WebSocket-Accept, for tests
        self.handshake_status = "101 Switching Protocols"
        # The real turn/completed may carry no items; answers are read from item/* notifications.
        self.complete_with_items = False
        # The real daemon unloads a thread nobody holds once its last subscriber leaves (after
        # thread_unload_delay_secs): thread/closed, then status notLoaded. Here it happens at once.
        self.unload_on_last_unsubscribe = False
        self._fail = {}  # method -> list of errors for the next calls
        self._ids = itertools.count(1)
        self._srv = None
        self._stop = False

    # lifecycle

    def start(self):
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.sock_path)
        s.listen(16)
        self._srv = s
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()
        return self

    def stop(self):
        self._stop = True
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        self.drop_connections()
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    def _accept(self):
        srv = self._srv
        while not self._stop:
            try:
                s, _ = srv.accept()
            except OSError:
                return
            c = Conn(self, s)
            with self.lock:
                self.conns.append(c)
            threading.Thread(target=c.serve, daemon=True).start()

    def _gone(self, conn):
        with self.cond:
            if conn in self.conns:
                self.conns.remove(conn)
            self.cond.notify_all()

    # scripting

    def create_thread(self, thread_id=None, cwd="/tmp/project", name=None, history=True, held=True):
        """A thread loaded in the daemon. history=False: fresh, thread/resume fails until its first prompt.
        held=False: no other client keeps it (see unload_on_last_unsubscribe)."""
        tid = thread_id or str(uuid.uuid4())
        with self.lock:
            t = FakeThread(tid, cwd, name, history, held)
            self.threads[tid] = t
        self.broadcast("thread/started", {"thread": t.wire()})
        return tid

    def start_turn(self, tid, text="hello from the terminal", client_id=None):
        """A turn not started by us (the person typed a prompt). Returns the turn id."""
        with self.lock:
            t = self.threads[tid]
            assert t.turn is None, "thread is busy"
            turn_id = self._begin(t)
        self._user_message(t, turn_id, [{"type": "text", "text": text, "text_elements": []}], client_id)
        return turn_id

    def agent_message(self, tid, text, phase="final_answer"):
        """An agent message in the running turn. phase: "commentary", "final_answer", "partial_answer" or None."""
        with self.lock:
            t = self.threads[tid]
            assert t.turn is not None, "no running turn"
            turn_id = t.turn["id"]
            item = {
                "type": "agentMessage",
                "id": "msg_%d" % next(self._ids),
                "text": "",
                "phase": phase,
                "moderation": None,
                "memoryCitation": None,
                "delivery": None,
                "questions": None,
            }
        self.subscribed_notify(tid, "item/started", {"item": item, "threadId": tid, "turnId": turn_id, "startedAtMs": int(time.time() * 1000)})
        if text:
            self.subscribed_notify(tid, "item/agentMessage/delta", {"threadId": tid, "turnId": turn_id, "itemId": item["id"], "delta": text})
        done = dict(item, text=text)
        with self.lock:
            t.turn["items"].append(done)
        self.subscribed_notify(tid, "item/completed", {"item": done, "threadId": tid, "turnId": turn_id, "completedAtMs": int(time.time() * 1000)})

    def complete_turn(self, tid, status="completed", error=None, with_items=None):
        """End the running turn: turn/completed, then thread/status/changed idle.

        turn/completed carries items: [] / itemsView "notLoaded" unless with_items (default
        self.complete_with_items) is set."""
        with self.lock:
            t = self.threads[tid]
            turn = t.turn
            assert turn is not None, "no running turn"
            t.turn = None
            turn = dict(turn, status=status, completedAt=_now(), durationMs=1)
            if error is not None:
                turn["error"] = {"message": error, "codexErrorInfo": None, "additionalDetails": None, "misalignment": None}
            t.turns.append(turn)
            t.status = {"type": "idle"}
        if with_items is None:
            with_items = self.complete_with_items
        wire = dict(turn, itemsView="full") if with_items else dict(turn, items=[], itemsView="notLoaded")
        self.subscribed_notify(tid, "turn/completed", {"threadId": tid, "turn": wire})
        self.broadcast("thread/status/changed", {"threadId": tid, "status": {"type": "idle"}})
        return turn["id"]

    def set_waiting(self, tid, flags=("waitingOnApproval",)):
        with self.lock:
            t = self.threads[tid]
            t.status = {"type": "active", "activeFlags": list(flags)}
        self.broadcast("thread/status/changed", {"threadId": tid, "status": dict(t.status)})

    def set_name(self, tid, name):
        with self.lock:
            self.threads[tid].name = name
        self.broadcast("thread/name/updated", {"threadId": tid, "threadName": name})

    def close_thread(self, tid):
        """The thread is unloaded: thread/closed, then thread/status/changed notLoaded."""
        with self.lock:
            t = self.threads[tid]
            t.loaded = False
            t.turn = None
            t.status = {"type": "notLoaded"}
            for c in self.conns:
                c.subscribed.discard(tid)
        self.broadcast("thread/closed", {"threadId": tid})
        self.broadcast("thread/status/changed", {"threadId": tid, "status": {"type": "notLoaded"}})

    def drop_connections(self):
        with self.lock:
            conns = list(self.conns)
        for c in conns:
            c.drop()

    def fail_next(self, method, message="injected failure", code=-32603, times=1):
        with self.lock:
            self._fail.setdefault(method, []).extend([(code, message)] * times)

    def ping(self, payload=b"hi"):
        for c in self._live():
            c.send_raw(ws.encode_frame(ws.OP_PING, payload, mask=False))

    def send_to_all(self, obj, fragmented=False):
        for c in self._live():
            (c.send_fragmented if fragmented else c.send_json)(obj)

    # queries

    def loaded(self):
        with self.lock:
            return [tid for tid, t in self.threads.items() if t.loaded]

    def thread(self, tid):
        return self.threads[tid]

    def busy(self, tid):
        with self.lock:
            return self.threads[tid].turn is not None

    def running_turn_id(self, tid):
        with self.lock:
            t = self.threads[tid].turn
            return t["id"] if t else None

    def calls(self, method):
        with self.lock:
            return [r for r in self.requests if r.get("method") == method]

    def subscribers(self, tid):
        with self.lock:
            return [c for c in self.conns if tid in c.subscribed]

    def wait_call(self, method, count=1, timeout=5.0, pred=None):
        """Wait until `count` requests of `method` (matching pred) have arrived; returns them."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                got = [r for r in self.requests if r.get("method") == method and (pred is None or pred(r))]
                if len(got) >= count:
                    return got
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError("no %d x %s within %.1fs; got %r" % (count, method, timeout, [r.get("method") for r in self.requests]))
                self.cond.wait(left)

    def wait_connections(self, n=1, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while len([c for c in self.conns if c.ready]) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError("no %d initialized connections" % n)
                self.cond.wait(left)

    # notifications

    def _live(self):
        with self.lock:
            return [c for c in self.conns if c.alive]

    def _note(self, method, params):
        return {"method": method, "params": params, "emittedAtMs": int(time.time() * 1000)}

    def broadcast(self, method, params):
        msg = self._note(method, params)
        for c in self._live():
            if c.initialized:
                c.send_json(msg)

    def subscribed_notify(self, tid, method, params):
        msg = self._note(method, params)
        for c in self._live():
            if tid in c.subscribed:
                c.send_json(msg)

    # turns

    def _begin(self, t):
        turn_id = str(uuid.uuid4())
        t.turn = _turn(turn_id)
        t.history = True
        t.status = {"type": "active", "activeFlags": []}
        self.subscribed_notify(t.id, "turn/started", {"threadId": t.id, "turn": _turn(turn_id)})
        self.broadcast("thread/status/changed", {"threadId": t.id, "status": dict(t.status)})
        return turn_id

    def _user_message(self, t, turn_id, inp, client_id):
        item = {"type": "userMessage", "id": "user_%d" % next(self._ids), "clientId": client_id, "content": inp}
        with self.lock:
            if t.turn is not None and t.turn["id"] == turn_id:
                t.turn["items"].append(item)
        now = int(time.time() * 1000)
        self.subscribed_notify(t.id, "item/started", {"item": item, "threadId": t.id, "turnId": turn_id, "startedAtMs": now})
        self.subscribed_notify(t.id, "item/completed", {"item": item, "threadId": t.id, "turnId": turn_id, "completedAtMs": now})

    # requests

    def _handle(self, conn, msg):
        with self.cond:
            self.requests.append(msg)
            self.cond.notify_all()
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if rid is None:  # client notification
            if method == "initialized":
                with self.cond:
                    conn.ready = True
                    self.cond.notify_all()
            return
        if method is None:  # a response to a server request: none are sent
            return

        def err(code, message):
            conn.send_json({"error": {"code": code, "message": message}, "id": rid})

        with self.lock:
            injected = self._fail.get(method)
            fail = injected.pop(0) if injected else None
        if fail is not None:
            return err(*fail)
        if method == "initialize":
            if conn.initialized:
                return err(INVALID_REQUEST, "Already initialized")
            conn.initialized = True
            conn.client_info = params.get("clientInfo")
            return conn.send_json({"id": rid, "result": {"userAgent": USER_AGENT, "codexHome": "/tmp/fake-codex-home", "platformFamily": "unix", "platformOs": "macos"}})
        if not conn.initialized:
            return err(INVALID_REQUEST, "Not initialized")
        h = getattr(self, "_m_" + method.replace("/", "_"), None)
        if h is None:
            return err(METHOD_NOT_FOUND, "unknown method: %s" % method)
        after = []
        try:
            result = h(conn, params, after)
        except _RpcError as e:
            return err(e.code, e.message)
        conn.send_json({"id": rid, "result": result})
        for f in after:
            f()

    def _loaded_thread(self, params):
        tid = params.get("threadId")
        t = self.threads.get(tid)
        if t is None or not t.loaded:
            raise _RpcError(INVALID_REQUEST, "thread not found: %s" % tid)
        return t

    def _m_thread_loaded_list(self, conn, params, after):
        return {"data": self.loaded(), "nextCursor": None}

    def _m_thread_resume(self, conn, params, after):
        tid = params.get("threadId")
        with self.lock:
            t = self.threads.get(tid)
            if t is None or not t.history:
                raise _RpcError(INVALID_REQUEST, "no rollout found for thread id %s" % tid)
            if not t.loaded:  # cold resume loads it again
                t.loaded = True
                t.status = {"type": "idle"}
            conn.subscribed.add(tid)
            wire = t.wire(with_turns=not params.get("excludeTurns"))
            if t.turn is not None and not params.get("excludeTurns"):
                wire["turns"].append(dict(t.turn))
        return {
            "thread": wire,
            "model": "gpt-fake",
            "modelProvider": "openai",
            "serviceTier": None,
            "disabledPluginIds": [],
            "cwd": t.cwd,
            "instructionSources": [],
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": {"type": "workspaceWrite"},
            "reasoningEffort": None,
            "collaborationMode": None,
            "turnsBackwardsCursor": None,
            "itemsBackwardsCursor": None,
        }

    def _m_thread_unsubscribe(self, conn, params, after):
        tid = params.get("threadId")
        with self.lock:
            t = self.threads.get(tid)
            if t is None or not t.loaded:
                return {"status": "notLoaded"}
            if tid not in conn.subscribed:
                return {"status": "notSubscribed"}
            conn.subscribed.discard(tid)
            unload = (
                self.unload_on_last_unsubscribe
                and not t.held
                and not any(tid in c.subscribed for c in self.conns)
            )
        if unload:
            after.append(lambda: self.close_thread(tid))
        return {"status": "unsubscribed"}

    def _m_turn_start(self, conn, params, after):
        inp = params.get("input") or []
        if not inp:
            raise _RpcError(INVALID_REQUEST, "input must not be empty")
        client_id = params.get("clientUserMessageId")
        with self.lock:
            t = self._loaded_thread(params)
            if t.turn is not None:  # busy: the input joins the running turn, no turn/started
                turn_id = t.turn["id"]
                joined = True
            else:
                turn_id = str(uuid.uuid4())
                joined = False
        if joined:
            after.append(lambda: self._user_message(t, turn_id, inp, client_id))
        else:
            def go():
                with self.lock:
                    t.turn = _turn(turn_id)
                    t.history = True
                    t.status = {"type": "active", "activeFlags": []}
                self.subscribed_notify(t.id, "turn/started", {"threadId": t.id, "turn": _turn(turn_id)})
                self.broadcast("thread/status/changed", {"threadId": t.id, "status": {"type": "active", "activeFlags": []}})
                self._user_message(t, turn_id, inp, client_id)
                if self.on_turn_start is not None:
                    self.on_turn_start(t.id, turn_id, params)
            with self.lock:  # mark busy now so a second turn/start before `after` runs joins this one
                t.turn = _turn(turn_id)
            after.append(go)
        return {"turn": _turn(turn_id)}

    def _m_turn_steer(self, conn, params, after):
        inp = params.get("input") or []
        expected = params.get("expectedTurnId") or ""
        if not expected:
            raise _RpcError(INVALID_REQUEST, "expectedTurnId must not be empty")
        if not inp:
            raise _RpcError(INVALID_REQUEST, "input must not be empty")
        with self.lock:
            t = self._loaded_thread(params)
            if t.turn is None:
                raise _RpcError(INVALID_REQUEST, "no active turn to steer")
            if t.turn["id"] != expected:
                raise _RpcError(INVALID_REQUEST, "expected active turn id `%s` but found `%s`" % (expected, t.turn["id"]))
            turn_id = t.turn["id"]
        after.append(lambda: self._user_message(t, turn_id, inp, params.get("clientUserMessageId")))
        return {"turnId": turn_id}


class _RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message
