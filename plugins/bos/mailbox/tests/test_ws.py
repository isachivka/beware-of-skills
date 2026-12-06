import base64
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from localmail import ws
from localmail.ws import WSClosed, WSError

from .fakecodex import INVALID_REQUEST, FakeCodex
from .helpers import wait_for

CLIENT_INFO = {"name": "mailbox", "title": None, "version": "0.1.0"}


class FakeBase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.sock_path = str(Path(t.name) / "c.sock")
        self.fake = FakeCodex(self.sock_path).start()
        self.addCleanup(self.fake.stop)
        self._ids = 0
        self.notes = []  # notifications read while waiting for something else

    def connect(self, init=False):
        c = ws.connect_unix(self.sock_path, timeout=5)
        self.addCleanup(c.close)
        if init:
            r = self.call(c, "initialize", {"clientInfo": CLIENT_INFO, "capabilities": None})
            self.assertIn("result", r)
            c.send_json({"method": "initialized"})
            self.fake.wait_connections(1)
        return c

    def call(self, c, method, params=None, timeout=5):
        """Send a request; return its response, keeping notifications that arrive before it."""
        self._ids += 1
        rid = self._ids
        c.send_json({"id": rid, "method": method, "params": params or {}})
        while True:
            m = c.recv_json(timeout)
            if m.get("id") == rid:
                return m
            self.notes.append(m)

    def next_note(self, c, method, timeout=5):
        for i, m in enumerate(self.notes):
            if m.get("method") == method:
                return self.notes.pop(i)
        deadline = time.monotonic() + timeout
        while True:
            m = c.recv_json(max(0.01, deadline - time.monotonic()))
            if m.get("method") == method:
                return m
            self.notes.append(m)

    def no_note(self, c, method, wait=0.3):
        try:
            while True:
                m = c.recv_json(wait)
                self.notes.append(m)
        except socket.timeout:
            pass
        self.assertEqual([m for m in self.notes if m.get("method") == method], [])

    def raw_conn(self):
        self.assertTrue(wait_for(lambda: self.fake.conns))
        return self.fake.conns[-1]


class WebSocketTest(FakeBase):
    def test_handshake_request_and_accept(self):
        self.connect()
        hs = self.fake.handshakes[0]
        self.assertEqual(hs["request_line"], "GET / HTTP/1.1")
        h = hs["headers"]
        self.assertEqual(h["upgrade"].lower(), "websocket")
        self.assertEqual(h["connection"].lower(), "upgrade")
        self.assertEqual(h["sec-websocket-version"], "13")
        self.assertEqual(len(base64.b64decode(h["sec-websocket-key"])), 16)

    def test_ws_path(self):
        ws.connect_unix(self.sock_path, ws_path="/rpc", timeout=5).close()
        self.assertEqual(self.fake.handshakes[0]["request_line"], "GET /rpc HTTP/1.1")

    def test_bad_accept_rejected(self):
        self.fake.accept_override = ws.accept_for("not-the-key")
        with self.assertRaisesRegex(WSError, "Sec-WebSocket-Accept"):
            ws.connect_unix(self.sock_path, timeout=5)

    def test_non_101_rejected(self):
        self.fake.handshake_status = "403 Forbidden"
        with self.assertRaisesRegex(WSError, "403"):
            ws.connect_unix(self.sock_path, timeout=5)

    def test_accept_value_rfc_example(self):
        self.assertEqual(ws.accept_for("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_json_round_trip_and_client_frames_masked(self):
        c = self.connect()
        r = self.call(c, "initialize", {"clientInfo": CLIENT_INFO, "capabilities": None})
        self.assertEqual(r["result"]["platformOs"], "macos")
        self.assertEqual(self.fake.protocol_errors, [])
        self.assertEqual(self.fake.requests[0]["params"]["clientInfo"], CLIENT_INFO)

    def test_unicode_and_large_messages(self):
        c = self.connect(init=True)
        text = "привет " * 20000  # > 65535 bytes: 64-bit length both ways
        conn = self.raw_conn()
        c.send_json({"method": "x/note", "params": {"text": text}})
        self.assertTrue(wait_for(lambda: self.fake.calls("x/note")))
        self.assertEqual(self.fake.calls("x/note")[0]["params"]["text"], text)
        sender = threading.Thread(target=conn.send_json, args=({"method": "big", "params": {"text": text}},))
        sender.start()
        self.addCleanup(sender.join, 5)
        self.assertEqual(self.next_note(c, "big")["params"]["text"], text)

    def test_server_ping_answered(self):
        c = self.connect(init=True)
        conn = self.raw_conn()
        self.fake.ping(b"abc")
        conn.send_json({"method": "after/ping", "params": {}})
        self.assertEqual(self.next_note(c, "after/ping")["method"], "after/ping")
        self.assertTrue(wait_for(lambda: conn.pongs))
        self.assertEqual(conn.pongs, [b"abc"])

    def test_fragmented_message_with_interleaved_ping(self):
        c = self.connect(init=True)
        conn = self.raw_conn()
        conn.send_raw(
            ws.encode_frame(ws.OP_TEXT, b'{"method":"frag","pa', mask=False, fin=False)
            + ws.encode_frame(ws.OP_CONT, b'rams":{"x":', mask=False, fin=False)
            + ws.encode_frame(ws.OP_PING, b"p", mask=False)
            + ws.encode_frame(ws.OP_CONT, b"1}}", mask=False, fin=True)
        )
        self.assertEqual(self.next_note(c, "frag")["params"], {"x": 1})
        self.assertTrue(wait_for(lambda: conn.pongs == [b"p"]))
        self.fake.send_to_all({"method": "frag2", "params": {"y": "z" * 50}}, fragmented=True)
        self.assertEqual(self.next_note(c, "frag2")["params"]["y"], "z" * 50)

    def test_timeout_keeps_partial_frame(self):
        c = self.connect(init=True)
        conn = self.raw_conn()
        frame = ws.encode_frame(ws.OP_TEXT, b'{"method":"slow","params":{}}', mask=False)
        conn.send_raw(frame[:5])
        with self.assertRaises(socket.timeout):
            c.recv_json(0.2)
        conn.send_raw(frame[5:])
        self.assertEqual(c.recv_json(2)["method"], "slow")

    def test_recv_timeout(self):
        c = self.connect(init=True)
        t0 = time.monotonic()
        with self.assertRaises(socket.timeout):
            c.recv_json(0.2)
        self.assertLess(time.monotonic() - t0, 2)

    def test_server_close_frame(self):
        c = self.connect(init=True)
        conn = self.raw_conn()
        conn.send_raw(ws.encode_frame(ws.OP_CLOSE, struct.pack("!H", 1001) + b"bye", mask=False))
        with self.assertRaises(WSClosed) as cm:
            c.recv_json(2)
        self.assertEqual(cm.exception.code, 1001)
        self.assertEqual(cm.exception.reason, "bye")
        with self.assertRaises(WSClosed):
            c.send_json({"method": "late"})

    def test_dropped_connection(self):
        c = self.connect(init=True)
        self.fake.drop_connections()
        with self.assertRaises(WSClosed):
            c.recv_json(2)

    def test_masked_server_frame_is_protocol_error(self):
        c = self.connect(init=True)
        self.raw_conn().send_raw(ws.encode_frame(ws.OP_TEXT, b"{}", mask=True))
        with self.assertRaises(WSClosed) as cm:
            c.recv_json(2)
        self.assertEqual(cm.exception.code, 1002)

    def test_client_close_sends_close_frame(self):
        c = self.connect(init=True)
        c.close()
        self.assertTrue(wait_for(lambda: self.fake.client_closes))
        self.assertEqual(struct.unpack("!H", self.fake.client_closes[0][:2])[0], 1000)
        with self.assertRaises(WSClosed):
            c.send_json({"method": "late"})

    def test_close_wakes_blocked_reader(self):
        c = self.connect(init=True)
        got = []

        def reader():
            try:
                c.recv_json(None)
            except Exception as e:
                got.append(e)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.1)
        c.close()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertIsInstance(got[0], WSClosed)

    def test_connect_refused(self):
        self.fake.stop()
        with self.assertRaises(OSError):
            ws.connect_unix(self.sock_path, timeout=1)


class FakeCodexTest(FakeBase):
    def test_requests_before_initialize_fail(self):
        c = self.connect()
        r = self.call(c, "thread/loaded/list")
        self.assertEqual(r["error"], {"code": INVALID_REQUEST, "message": "Not initialized"})
        self.assertNotIn("jsonrpc", r)

    def test_initialize_result(self):
        c = self.connect()
        r = self.call(c, "initialize", {"clientInfo": CLIENT_INFO, "capabilities": None})
        self.assertEqual(set(r["result"]), {"userAgent", "codexHome", "platformFamily", "platformOs"})
        self.assertEqual(self.raw_conn().client_info, CLIENT_INFO)

    def test_loaded_list_and_thread_started(self):
        c = self.connect(init=True)
        tid = self.fake.create_thread(cwd="/w/a")
        n = self.next_note(c, "thread/started")
        self.assertEqual(n["params"]["thread"]["id"], tid)
        self.assertEqual(n["params"]["thread"]["cwd"], "/w/a")
        r = self.call(c, "thread/loaded/list")
        self.assertEqual(r["result"], {"data": [tid], "nextCursor": None})

    def test_resume_returns_cwd_name_status(self):
        c = self.connect(init=True)
        tid = self.fake.create_thread(cwd="/w/a", name="Fixer")
        r = self.call(c, "thread/resume", {"threadId": tid})["result"]
        self.assertEqual(r["cwd"], "/w/a")
        self.assertEqual(r["thread"]["cwd"], "/w/a")
        self.assertEqual(r["thread"]["name"], "Fixer")
        self.assertEqual(r["thread"]["status"], {"type": "idle"})

    def test_resume_fresh_thread_fails_until_first_prompt(self):
        c = self.connect(init=True)
        tid = self.fake.create_thread(history=False)
        r = self.call(c, "thread/resume", {"threadId": tid})
        self.assertEqual(r["error"]["code"], INVALID_REQUEST)
        self.assertEqual(r["error"]["message"], "no rollout found for thread id %s" % tid)
        self.fake.start_turn(tid, "first prompt")
        r = self.call(c, "thread/resume", {"threadId": tid})["result"]
        self.assertEqual(r["thread"]["status"], {"type": "active", "activeFlags": []})

    def _subscribed(self, cwd="/w/a", **kw):
        c = self.connect(init=True)
        tid = self.fake.create_thread(cwd=cwd, **kw)
        self.assertIn("result", self.call(c, "thread/resume", {"threadId": tid}))
        return c, tid

    def test_turn_start_on_idle_thread(self):
        c, tid = self._subscribed()
        seen = []
        self.fake.on_turn_start = lambda t, turn, p: seen.append((t, turn))
        inp = [{"type": "text", "text": "hi", "text_elements": []}]
        r = self.call(c, "turn/start", {"threadId": tid, "input": inp, "clientUserMessageId": "mailbox-message-7"})
        turn_id = r["result"]["turn"]["id"]
        self.assertEqual(r["result"]["turn"]["status"], "inProgress")
        started = self.next_note(c, "turn/started")["params"]
        self.assertEqual((started["threadId"], started["turn"]["id"]), (tid, turn_id))
        st = self.next_note(c, "thread/status/changed")["params"]
        self.assertEqual(st, {"threadId": tid, "status": {"type": "active", "activeFlags": []}})
        item = self.next_note(c, "item/completed")["params"]
        self.assertEqual(item["turnId"], turn_id)
        self.assertEqual(item["item"]["type"], "userMessage")
        self.assertEqual(item["item"]["clientId"], "mailbox-message-7")
        self.assertEqual(item["item"]["content"], inp)
        self.assertTrue(wait_for(lambda: seen))
        self.assertEqual(seen, [(tid, turn_id)])

        self.fake.agent_message(tid, "looking", phase="commentary")
        self.fake.agent_message(tid, "the answer", phase="final_answer")
        done = self.fake.complete_turn(tid)
        self.assertEqual(done, turn_id)
        agent = [n["params"]["item"] for n in self.notes if n.get("method") == "item/completed"]
        while len(agent) < 2:
            agent.append(self.next_note(c, "item/completed")["params"]["item"])
        self.assertEqual([(a["text"], a["phase"]) for a in agent], [("looking", "commentary"), ("the answer", "final_answer")])
        tc = self.next_note(c, "turn/completed")["params"]
        self.assertEqual((tc["threadId"], tc["turn"]["id"], tc["turn"]["status"]), (tid, turn_id, "completed"))
        self.assertEqual((tc["turn"]["items"], tc["turn"]["itemsView"]), ([], "notLoaded"))
        st = self.next_note(c, "thread/status/changed")["params"]
        self.assertEqual(st["status"], {"type": "idle"})

    def test_turn_completed_items_opt_in(self):
        c, tid = self._subscribed()
        self.fake.complete_with_items = True
        self.fake.start_turn(tid, "typed")
        self.fake.agent_message(tid, "answer")
        self.fake.complete_turn(tid)
        tc = self.next_note(c, "turn/completed")["params"]["turn"]
        self.assertEqual(([i["type"] for i in tc["items"]], tc["itemsView"]), (["userMessage", "agentMessage"], "full"))
        self.fake.start_turn(tid, "again")
        self.fake.complete_turn(tid, with_items=False)
        self.assertEqual(self.next_note(c, "turn/completed")["params"]["turn"]["items"], [])

    def test_unload_on_last_unsubscribe(self):
        self.fake.unload_on_last_unsubscribe = True
        c, held = self._subscribed()
        free = self.fake.create_thread(held=False)
        self.call(c, "thread/resume", {"threadId": free})
        self.assertEqual(self.call(c, "thread/unsubscribe", {"threadId": held})["result"], {"status": "unsubscribed"})
        self.assertEqual(self.call(c, "thread/unsubscribe", {"threadId": free})["result"], {"status": "unsubscribed"})
        self.assertEqual(self.next_note(c, "thread/closed")["params"], {"threadId": free})
        self.assertEqual(self.call(c, "thread/loaded/list")["result"]["data"], [held])
        r = self.call(c, "thread/resume", {"threadId": free})["result"]  # cold resume loads it again
        self.assertEqual(r["thread"]["status"], {"type": "idle"})
        self.assertEqual(sorted(self.fake.loaded()), sorted([held, free]))

    def test_bad_client_json_recorded(self):
        c = self.connect(init=True)
        c.send_text("{not json")
        self.assertIn("result", self.call(c, "thread/loaded/list"))
        self.assertEqual(len(self.fake.protocol_errors), 1)
        self.assertIn("bad JSON", self.fake.protocol_errors[0])

    def test_turn_start_on_busy_thread_joins_running_turn(self):
        c, tid = self._subscribed()
        running = self.fake.start_turn(tid, "typed by the person")
        self.next_note(c, "turn/started")
        inp = [{"type": "text", "text": "framed", "text_elements": []}]
        r = self.call(c, "turn/start", {"threadId": tid, "input": inp, "clientUserMessageId": "mailbox-message-9"})
        self.assertEqual(r["result"]["turn"]["id"], running)
        user = None
        while user is None:
            p = self.next_note(c, "item/completed")["params"]
            if p["item"].get("clientId") == "mailbox-message-9":
                user = p
        self.assertEqual(user["turnId"], running)
        self.no_note(c, "turn/started")

    def test_turn_steer(self):
        c, tid = self._subscribed()
        inp = [{"type": "text", "text": "now", "text_elements": []}]
        r = self.call(c, "turn/steer", {"threadId": tid, "input": inp, "clientUserMessageId": "m1", "expectedTurnId": "x"})
        self.assertEqual(r["error"]["message"], "no active turn to steer")
        running = self.fake.start_turn(tid)
        r = self.call(c, "turn/steer", {"threadId": tid, "input": inp, "clientUserMessageId": "m1", "expectedTurnId": "other"})
        self.assertEqual(r["error"]["message"], "expected active turn id `other` but found `%s`" % running)
        r = self.call(c, "turn/steer", {"threadId": tid, "input": inp, "clientUserMessageId": "m2", "expectedTurnId": running})
        self.assertEqual(r["result"], {"turnId": running})
        while True:
            p = self.next_note(c, "item/completed")["params"]
            if p["item"].get("clientId") == "m2":
                break
        self.assertEqual(p["turnId"], running)
        steer = self.fake.calls("turn/steer")[-1]["params"]
        self.assertEqual(set(steer), {"threadId", "input", "clientUserMessageId", "expectedTurnId"})

    def test_unsubscribe_stops_turn_notifications(self):
        c, tid = self._subscribed()
        self.assertEqual(self.call(c, "thread/unsubscribe", {"threadId": tid})["result"], {"status": "unsubscribed"})
        self.assertEqual(self.call(c, "thread/unsubscribe", {"threadId": tid})["result"], {"status": "notSubscribed"})
        self.assertEqual(self.call(c, "thread/unsubscribe", {"threadId": "nope"})["result"], {"status": "notLoaded"})
        self.fake.start_turn(tid)
        self.next_note(c, "thread/status/changed")  # thread-level notifications still arrive
        self.no_note(c, "turn/started")
        self.assertEqual(self.fake.subscribers(tid), [])

    def test_name_updated(self):
        c, tid = self._subscribed()
        self.fake.set_name(tid, "Renamed")
        self.assertEqual(self.next_note(c, "thread/name/updated")["params"], {"threadId": tid, "threadName": "Renamed"})

    def test_close_thread(self):
        c, tid = self._subscribed()
        self.fake.close_thread(tid)
        self.assertEqual(self.next_note(c, "thread/closed")["params"], {"threadId": tid})
        st = self.next_note(c, "thread/status/changed")["params"]
        self.assertEqual(st["status"], {"type": "notLoaded"})
        self.assertEqual(self.call(c, "thread/loaded/list")["result"]["data"], [])
        r = self.call(c, "turn/start", {"threadId": tid, "input": [{"type": "text", "text": "x", "text_elements": []}]})
        self.assertEqual(r["error"]["message"], "thread not found: %s" % tid)

    def test_fail_next_and_records(self):
        c = self.connect(init=True)
        self.fake.fail_next("thread/loaded/list", "boom")
        self.assertEqual(self.call(c, "thread/loaded/list")["error"]["message"], "boom")
        self.assertIn("result", self.call(c, "thread/loaded/list"))
        self.assertEqual([r["method"] for r in self.fake.requests], ["initialize", "initialized", "thread/loaded/list", "thread/loaded/list"])
        self.assertEqual(len(self.fake.wait_call("thread/loaded/list", 2)), 2)

    def test_drop_then_reconnect(self):
        c = self.connect(init=True)
        self.fake.drop_connections()
        with self.assertRaises(WSClosed):
            c.recv_json(2)
        c2 = self.connect(init=True)
        self.assertIn("result", self.call(c2, "thread/loaded/list"))

    def test_unknown_method(self):
        c = self.connect(init=True)
        self.assertEqual(self.call(c, "no/such")["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
