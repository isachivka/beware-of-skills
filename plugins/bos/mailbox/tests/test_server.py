import json
import os
import socket
import stat
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from localmail import PROTOCOL, VERSION, cli, client, guard, paths, registry, server
from localmail.client import ClientError

from . import helpers
from .helpers import StreamReader, tcp, wait_for

A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"


def reg_body(sid, cwd, load="L1", protocol=PROTOCOL, **kw):
    b = {
        "session_id": sid,
        "harness": "claude-code",
        "cwd": cwd,
        "module_version": VERSION,
        "protocol": protocol,
        "load_id": load,
    }
    b.update(kw)
    return b


class InProcess(unittest.TestCase):
    """A Server started inside the test process (short intervals)."""

    ping_interval = 10.0

    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.srv = self.start()

    def start(self, **kw):
        kw.setdefault("ping_interval", self.ping_interval)
        kw.setdefault("tick_interval", 0.2)
        srv = server.Server(self.dir, log=True, **kw)
        srv.start()
        self.addCleanup(srv.stop)
        self.token = (self.dir / "token").read_text().strip()
        return srv

    def m(self, path, body=None, method="POST"):
        return tcp(self.srv.port, self.token, method, path, body)

    def register(self, sid, cwd, **kw):
        st, r = self.m("/m/register", reg_body(sid, cwd, **kw))
        self.assertEqual(st, 200, r)
        return r

    def open_stream(self, sid, load="L1"):
        s = client.stream(sid, load, state_dir=self.dir)
        self.addCleanup(s.close)
        return s


class StateFilesTest(InProcess):
    def test_files_user_only(self):
        self.register(A, "/w/alpha")
        self.assertEqual(stat.S_IMODE(os.stat(str(self.dir)).st_mode), 0o700)
        for name in ("token", "daemon.json", "daemon.lock", "daemon.sock", "daemon.log", "names.json"):
            p = self.dir / name
            self.assertTrue(p.exists(), name)
            self.assertEqual(stat.S_IMODE(os.lstat(str(p)).st_mode), 0o600, name)

    def test_daemon_json(self):
        d = json.loads((self.dir / "daemon.json").read_text())
        self.assertEqual(d, {"port": self.srv.port, "pid": os.getpid(), "version": VERSION, "protocol": PROTOCOL})

    def test_token_never_logged(self):
        self.register(A, "/w/alpha")
        tcp(self.srv.port, "bad", "POST", "/m/heartbeat", {"session_id": A, "load_id": "L1", "seq": 1})
        self.assertNotIn(self.token, (self.dir / "daemon.log").read_text())

    def test_constants(self):
        self.assertEqual(server.PING_INTERVAL, 10.0)
        self.assertEqual(server.TICK_INTERVAL, 10.0)
        self.assertEqual(server.MAX_BODY, 1 << 20)
        self.assertEqual(server.LOG_CAP, 1 << 20)


class GuardOnTcpTest(InProcess):
    def test_tcp_guarded(self):
        body = reg_body(A, "/w/alpha")
        self.assertEqual(tcp(self.srv.port, "nope", "POST", "/m/register", body)[0], 401)
        self.assertEqual(tcp(self.srv.port, self.token, "POST", "/m/register", body, {"Origin": "x"})[0], 403)
        self.assertEqual(tcp(self.srv.port, self.token, "POST", "/m/register", body, {"Host": "evil:1"})[0], 403)

    def test_cli_routes_not_on_tcp_and_module_routes_not_on_unix(self):
        self.assertEqual(self.m("/status", method="GET")[0], 404)
        with self.assertRaises(ClientError) as cm:
            client.call("POST", "/m/register", reg_body(A, "/w/a"), state_dir=self.dir)
        self.assertEqual(cm.exception.status, 404)


class ProtocolTest(InProcess):
    def test_register_answers(self):
        r = self.register(A, "/w/alpha")
        self.assertEqual(r["name"], "alpha")
        self.assertEqual(r["protocol"], PROTOCOL)
        self.assertEqual(r["server_version"], VERSION)
        self.assertTrue(os.path.isabs(r["mailbox_bin"]))
        self.assertEqual(r["mailbox_bin"], str(Path(helpers.PKG).parent / "bin" / "mailbox"))
        self.assertTrue(os.path.exists(r["mailbox_bin"]))

    def test_newer_protocol_409(self):
        st, r = self.m("/m/register", reg_body(A, "/w/alpha", protocol=PROTOCOL + 1))
        self.assertEqual(st, 409)
        self.assertEqual(r["max_protocol"], PROTOCOL)
        self.assertIn("error", r)

    def test_body_cap_413(self):
        req = (
            b"POST /send HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n" % (server.MAX_BODY + 1)
        )
        out = helpers.unix_raw(self.dir / "daemon.sock", req)
        self.assertTrue(out.startswith(b"HTTP/1.1 413"), out[:80])
        tcp_req = req.replace(b"/send", b"/m/send").replace(
            b"Host: localhost", b"Host: 127.0.0.1:%d\r\nAuthorization: Bearer %s" % (self.srv.port, self.token.encode())
        )
        out = helpers.tcp_raw(self.srv.port, tcp_req)
        self.assertTrue(out.startswith(b"HTTP/1.1 413"), out[:80])

    def test_body_at_cap_is_read(self):
        self.register(A, "/w/alpha")
        text = "x" * (server.MAX_BODY - 200)
        with self.assertRaises(ClientError) as cm:
            client.call("POST", "/send", {"to": "nobody", "text": text}, state_dir=self.dir)
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("no session named nobody", str(cm.exception))

    def test_bad_json_400(self):
        self.assertEqual(tcp(self.srv.port, self.token, "POST", "/m/send", raw=b"{nope")[0], 400)

    def test_heartbeat_unknown_404_then_ok(self):
        hb = {"session_id": A, "load_id": "L1", "seq": 1}
        self.assertEqual(self.m("/m/heartbeat", hb)[0], 404)
        self.register(A, "/w/alpha")
        self.assertEqual(self.m("/m/heartbeat", hb), (200, {"name": "alpha"}))

    def test_events_activity_and_stale_seq(self):
        self.register(A, "/w/alpha")
        self.register(B, "/w/beta")
        self.open_stream(B)
        ev = {"session_id": B, "load_id": "L1"}
        self.assertEqual(self.m("/m/event", dict(ev, seq=5, type="turn-start"))[0], 200)
        self.assertEqual(self.srv.registry.get(B).activity, "running")
        st, r = self.m("/m/send", {"session_id": A, "to": "beta", "text": "hi", "kind": "message"})
        self.assertEqual(st, 200)
        self.assertIn("in the middle of a turn", r["note"])
        self.m("/m/event", dict(ev, seq=4, type="turn-end"))  # stale: dropped
        self.assertEqual(self.srv.registry.get(B).activity, "running")
        self.m("/m/event", dict(ev, seq=6, type="dialog-open"))
        self.assertEqual(self.srv.registry.get(B).activity, "waiting")
        self.m("/m/event", dict(ev, seq=7, type="turn-end"))
        self.assertEqual(self.srv.registry.get(B).activity, "idle")
        self.assertEqual(
            self.m("/m/event", dict(ev, seq=8, type="title", title="Fix the Parser")), (200, {"name": "fix-the-parser"})
        )
        self.assertEqual(self.srv.registry.get(B).name, "fix-the-parser")
        self.assertEqual(self.m("/m/event", dict(ev, seq=8, type="turn-end")), (200, {"dropped": True, "name": "fix-the-parser"}))
        self.assertEqual(self.m("/m/heartbeat", {"session_id": B, "load_id": "L1", "seq": 10}), (200, {"name": "fix-the-parser"}))
        self.assertEqual(self.m("/m/event", dict(ev, seq=9, type="bogus"))[0], 400)

    def test_name_tag_sessions_end(self):
        self.register(A, "/w/alpha")
        self.assertEqual(self.m("/m/name", {"session_id": A, "name": "boss"}), (200, {"name": "boss"}))
        st, r = self.m("/m/name", {"session_id": A, "name": "bad name"})
        self.assertEqual(st, 409)
        self.assertIn("cannot rename", r["error"])
        st, r = self.m("/m/tag", {"session_id": A, "tags": {"team": "jsf"}})
        self.assertEqual((st, r["tags"]), (200, {"team": "jsf"}))
        st, r = self.m("/m/sessions", method="GET")
        self.assertEqual([s["name"] for s in r["sessions"]], ["boss"])
        self.assertTrue(r["sessions"][0]["live"])
        self.assertEqual(client.call("POST", "/name", {"ref": "boss", "name": "chief"}, state_dir=self.dir)["name"], "chief")
        self.assertEqual(self.m("/m/end", {"session_id": A, "load_id": "L1"}), (200, {}))
        self.assertEqual(client.call("GET", "/sessions", state_dir=self.dir)["sessions"], [])

    def test_status(self):
        st = client.call("GET", "/status", state_dir=self.dir)
        self.assertEqual((st["pid"], st["version"], st["protocol"], st["port"]), (os.getpid(), VERSION, PROTOCOL, self.srv.port))
        self.assertNotIn(self.token, json.dumps(st))


class DeliveryTest(InProcess):
    def setUp(self):
        super().setUp()
        self.register(A, "/w/alpha")
        self.register(B, "/w/beta")

    def test_no_stream_refused(self):
        with self.assertRaises(ClientError) as cm:
            client.call("POST", "/send", {"to": "beta", "text": "hi"}, state_dir=self.dir)
        self.assertIn("beta has no message stream open; send again in a moment", str(cm.exception))

    def test_cli_send_stream_and_taken(self):
        s = self.open_stream(B)
        self.assertEqual(next(s), {"type": "ping"})
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        item = next(s)
        self.assertEqual(
            item,
            {"type": "message", "id": r["message_id"], "kind": "message", "from": {"name": "mailbox", "harness": "cli"}, "text": "hello"},
        )
        st, _ = self.m("/m/delivery", {"session_id": B, "load_id": "L1", "seq": 1, "message_id": item["id"], "fate": "taken"})
        self.assertEqual(st, 200)
        self.assertEqual(self.srv.store.get(item["id"]).state, "taken")

    def test_module_send_reply_rule(self):
        s = self.open_stream(B)
        next(s)
        st, r = self.m("/m/send", {"session_id": A, "to": "beta", "text": "q?", "kind": "message"})
        self.assertEqual(st, 200, r)
        item = next(s)
        self.assertEqual(item["from"], {"name": "alpha", "harness": "claude-code"})
        self.open_stream(A)
        wait_for(lambda: self.srv.streams_open(A))
        st, r = self.m("/m/send", {"session_id": B, "to": "alpha", "text": "a", "kind": "reply"})
        self.assertEqual(st, 200, r)
        st, r = self.m("/m/send", {"session_id": B, "to": "alpha", "text": "a2", "kind": "reply"})
        self.assertEqual(st, 400)
        self.assertIn("not sent you a message", r["error"])

    def test_new_load_refuses_in_flight(self):
        s = self.open_stream(B)
        next(s)
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        next(s)
        self.register(B, "/w/beta", load="L2")
        m = self.srv.store.get(r["message_id"])
        self.assertEqual((m.state, m.reason), ("refused", "session reloaded before delivery"))

    def test_same_load_reregister_keeps_in_flight(self):
        s = self.open_stream(B)
        next(s)
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        next(s)
        self.register(B, "/w/beta", load="L1")
        self.assertEqual(self.srv.store.get(r["message_id"]).state, "at-session")

    def test_end_drops_queue(self):
        s = self.open_stream(B)
        next(s)
        reader = StreamReader(s)
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        self.m("/m/end", {"session_id": B, "load_id": "L1"})
        m = self.srv.store.get(r["message_id"])
        self.assertEqual((m.state, m.reason), ("removed", server.ENDED))
        self.assertTrue(wait_for(lambda: reader.items and reader.items[-1]["type"] == "closed", 3))
        self.assertEqual(self.srv.streams_open(B), 0)

    def test_end_needs_the_current_load(self):
        s = self.open_stream(B)
        next(s)
        st, r = self.m("/m/end", {"session_id": B})
        self.assertEqual(st, 400)
        self.assertIn("load_id", r["error"])
        self.register(B, "/w/beta", load="L2")  # a newer load holds the id
        st, r = self.m("/m/end", {"session_id": B, "load_id": "L1"})  # the old one exits late
        self.assertEqual((st, r), (200, {}))
        self.assertFalse(self.srv.registry.get(B).ended)
        st, r = self.m("/m/end", {"session_id": B, "load_id": "L2"})
        self.assertEqual((st, r), (200, {}))
        self.assertTrue(self.srv.registry.get(B).ended)

    def test_failed_stream_write_requeues_front(self):
        s = self.open_stream(B)
        self.assertEqual(next(s), {"type": "ping"})
        real = server.Server._write
        self.srv._write = lambda h, item: False if item["type"] == "message" else real(h, item)
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        self.assertTrue(wait_for(lambda: self.srv.streams_open(B) == 0, 3))
        m = self.srv.store.get(r["message_id"])
        self.assertEqual(m.state, "queued")
        del self.srv._write
        s2 = self.open_stream(B)
        next(s2)
        self.assertEqual(next(s2)["id"], r["message_id"])

    def test_new_stream_rehands_in_flight(self):
        s = client.stream(B, "L1", state_dir=self.dir)
        next(s)
        r = client.call("POST", "/send", {"to": "beta", "text": "hello"}, state_dir=self.dir)
        self.assertEqual(next(s)["id"], r["message_id"])
        s.close()
        s2 = self.open_stream(B)
        next(s2)
        self.assertEqual(next(s2)["id"], r["message_id"])

    def test_stream_unknown_session_404(self):
        with self.assertRaises(ClientError) as cm:
            next(client.stream("nope-nope-nope", "L1", state_dir=self.dir))
        self.assertEqual(cm.exception.status, 404)

    def test_stream_stale_or_missing_load_refused(self):
        with self.assertRaises(ClientError) as cm:
            client.stream(B, "L0", state_dir=self.dir)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(self.srv.streams_open(B), 0)
        with self.assertRaises(ClientError) as cm:
            client.call("GET", "/stream/" + B, state_dir=self.dir)
        self.assertEqual(cm.exception.status, 400)

    def test_second_stream_replaces_first_delivered_once(self):
        first = StreamReader(self.open_stream(B))
        self.assertTrue(wait_for(lambda: first.items, 3))
        second = StreamReader(self.open_stream(B))
        self.assertTrue(wait_for(lambda: first.items[-1]["type"] == "closed", 3))
        self.assertTrue(wait_for(lambda: second.items, 3))
        self.assertEqual(self.srv.streams_open(B), 1)
        r = client.call("POST", "/send", {"to": "beta", "text": "once"}, state_dir=self.dir)
        self.assertTrue(wait_for(lambda: second.messages(), 3))
        time.sleep(0.3)
        self.assertEqual([m["id"] for m in second.messages()], [r["message_id"]])
        self.assertEqual(first.messages(), [])

    def test_in_flight_moves_to_the_replacing_stream_only(self):
        first = self.open_stream(B)
        next(first)
        r = client.call("POST", "/send", {"to": "beta", "text": "moved"}, state_dir=self.dir)
        self.assertEqual(next(first)["id"], r["message_id"])  # handed, not reported
        reader = StreamReader(first)
        second = StreamReader(self.open_stream(B))
        self.assertTrue(wait_for(lambda: second.messages(), 3))
        self.assertTrue(wait_for(lambda: reader.items and reader.items[-1]["type"] == "closed", 3))
        self.assertEqual([m["id"] for m in second.messages()], [r["message_id"]])
        self.assertEqual(reader.messages(), [])

    def test_reregister_with_new_load_ends_old_stream(self):
        reader = StreamReader(self.open_stream(B))
        self.assertTrue(wait_for(lambda: reader.items, 3))
        self.register(B, "/w/beta", load="L2")
        self.assertTrue(wait_for(lambda: reader.items[-1]["type"] == "closed", 3))
        self.assertEqual(self.srv.streams_open(B), 0)
        s2 = self.open_stream(B, load="L2")
        self.assertEqual(next(s2), {"type": "ping"})


class NoticeTest(InProcess):
    """I1: the sender session is told when its queued message is not delivered."""

    def setUp(self):
        super().setUp()
        self.register(A, "/w/alpha")
        self.register(B, "/w/beta")
        self.alpha = StreamReader(self.open_stream(A))
        self.beta = self.open_stream(B)
        next(self.beta)

    def send_ab(self, text="q?"):
        st, r = self.m("/m/send", {"session_id": A, "to": "beta", "text": text, "kind": "message"})
        self.assertEqual(st, 200, r)
        return r["message_id"]

    def notice(self):
        self.assertTrue(wait_for(lambda: self.alpha.messages(), 3))
        [n] = self.alpha.messages()
        self.assertEqual((n["kind"], n["from"]["name"]), ("reply", "mailbox"))
        return n["text"]

    def test_module_drop_is_reported(self):
        mid = self.send_ab()
        self.assertEqual(next(self.beta)["id"], mid)
        st, _ = self.m("/m/delivery", {"session_id": B, "message_id": mid, "fate": "refused", "reason": "prompt refused by Claude Code"})
        self.assertEqual(st, 200)
        self.assertEqual(self.notice(), "Not delivered to beta: prompt refused by Claude Code")

    def test_reload_is_reported(self):
        mid = self.send_ab()
        self.assertEqual(next(self.beta)["id"], mid)
        self.register(B, "/w/beta", load="L2")
        self.assertEqual(self.notice(), "Not delivered to beta: " + server.RELOADED)

    def test_ended_target_is_reported(self):
        mid = self.send_ab()
        self.assertEqual(next(self.beta)["id"], mid)  # handed out, never reported
        self.m("/m/end", {"session_id": B, "load_id": "L1"})
        self.assertEqual(self.notice(), "Not delivered to beta: " + server.ENDED)

    def test_send_time_refusal_gives_no_notice(self):
        st, r = self.m("/m/send", {"session_id": A, "to": "nobody", "text": "x", "kind": "message"})
        self.assertEqual(st, 400)
        st, r = self.m("/m/send", {"session_id": A, "to": "beta", "text": "x", "kind": "reply"})
        self.assertEqual(st, 400)
        time.sleep(0.3)
        self.assertEqual(self.alpha.messages(), [])


class PingTest(InProcess):
    ping_interval = 0.3

    def test_ping_at_once_and_when_idle(self):
        self.register(B, "/w/beta")
        s = self.open_stream(B)
        t0 = time.monotonic()
        self.assertEqual(next(s), {"type": "ping"})
        self.assertEqual(next(s), {"type": "ping"})
        self.assertLess(time.monotonic() - t0, 2.0)


class TickTest(InProcess):
    def test_tick_prunes_and_drops_dead_hooked(self):
        alive = {"v": True}
        self.srv.registry._pid_alive = lambda pid: alive["v"]
        s = self.srv.registry.register("hooked-1", "codex-hooked", "/w/h", pid=999999)
        s.last_seen -= 100
        self.srv.store._queues["hooked-1"] = []
        dropped = []
        orig = self.srv.store.drop_for
        self.srv.store.drop_for = lambda sid, reason: (dropped.append((sid, reason)), orig(sid, reason))
        alive["v"] = False
        self.assertTrue(wait_for(lambda: self.srv.registry.get("hooked-1").ended, 3))
        self.assertTrue(wait_for(lambda: dropped, 3))
        self.assertEqual(dropped[0][0], "hooked-1")


class OfflinePruneTest(InProcess):
    """I4: a Claude session offline for over an hour is ended; its queue goes with a notice to senders."""

    def test_offline_claude_session_ended_and_senders_told(self):
        self.register(A, "/w/alpha")
        self.register(B, "/w/beta")
        alpha = StreamReader(self.open_stream(A))
        beta = self.open_stream(B)
        next(beta)
        st, r = self.m("/m/send", {"session_id": A, "to": "beta", "text": "q?", "kind": "message"})
        self.assertEqual(st, 200, r)
        self.assertEqual(next(beta)["id"], r["message_id"])  # handed out; beta then vanishes without /m/end
        self.srv.registry.get(B).last_seen -= registry.OFFLINE_END + 1
        self.assertTrue(wait_for(lambda: self.srv.registry.get(B).ended, 3))
        self.assertFalse(self.srv.registry.get(A).ended)
        self.assertTrue(wait_for(lambda: alpha.messages(), 3))
        self.assertEqual(alpha.messages()[0]["text"], "Not delivered to beta: " + server.OFFLINE)
        self.assertEqual(self.srv.store.get(r["message_id"]).state, "removed")
        self.assertNotIn("beta", [s["name"] for s in client.call("GET", "/sessions", state_dir=self.dir)["sessions"]])
        # it comes back later: registers again under its name
        self.assertEqual(self.register(B, "/w/beta", load="L2")["name"], "beta")



class SleepGapTest(InProcess):
    def start(self, **kw):
        kw["tick_interval"] = 1000.0  # ticks only when the test calls tick()
        return super().start(**kw)

    def test_sleep_gap_gives_a_fresh_hour(self):
        self.register(B, "/w/beta")
        self.srv.registry.get(B).last_seen -= registry.OFFLINE_END + 1
        self.srv._last_tick = time.time() - 3600  # the machine slept through the ticks
        self.srv.tick()
        self.assertFalse(self.srv.registry.get(B).ended)
        self.srv.registry.get(B).last_seen -= registry.OFFLINE_END + 1
        self.srv.tick()  # no gap now: ended
        self.assertTrue(self.srv.registry.get(B).ended)


class LogCapTest(unittest.TestCase):
    def test_truncated_past_cap(self):
        d = helpers.tmpdir(self)
        d.mkdir(parents=True)
        (d / "daemon.log").write_bytes(b"x" * (server.LOG_CAP + 10))
        srv = server.Server(d, log=True)
        srv.start()
        self.addCleanup(srv.stop)
        self.assertLess((d / "daemon.log").stat().st_size, server.LOG_CAP)


class StartupTest(unittest.TestCase):
    def test_stale_socket_removed(self):
        d = helpers.tmpdir(self)
        d.mkdir(parents=True)
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(d / "daemon.sock"))
        stale.close()
        srv = server.Server(d, log=True)
        srv.start()
        self.addCleanup(srv.stop)
        self.assertIn("pid", client.call("GET", "/status", state_dir=d))

    def test_socket_path_too_long(self):
        d = helpers.tmpdir(self) / ("x" * 120)
        with self.assertRaises(server.ServerError) as cm:
            server.Server(d, log=True).start()
        self.assertIn("socket path too long", str(cm.exception))
        self.assertIn("MAILBOX_HOME", str(cm.exception))
        self.assertFalse((d / "daemon.json").exists())

    def test_stop_removes_daemon_json_and_socket(self):
        d = helpers.tmpdir(self)
        srv = server.Server(d, log=True)
        srv.start()
        srv.stop()
        self.assertFalse((d / "daemon.json").exists())
        self.assertFalse((d / "daemon.sock").exists())
        srv2 = server.Server(d, log=True)
        srv2.start()  # lock released
        srv2.stop()


class RestartTest(unittest.TestCase):
    """RF1: an item handed out before a restart is handed again once, under the same id."""

    def test_restart_rehands_once(self):
        d = helpers.tmpdir(self)
        srv = server.Server(d, log=True)
        srv.start()
        tok = (d / "token").read_text().strip()
        tcp(srv.port, tok, "POST", "/m/register", reg_body(B, "/w/beta"))
        s = client.stream(B, "L1", state_dir=d)
        next(s)
        r = client.call("POST", "/send", {"to": "beta", "text": "survive"}, state_dir=d)
        self.assertEqual(next(s)["id"], r["message_id"])
        s.close()
        srv.stop()

        srv = server.Server(d, log=True, ping_interval=0.2)
        srv.start()
        self.addCleanup(srv.stop)
        st, _ = tcp(srv.port, tok, "POST", "/m/heartbeat", {"session_id": B, "load_id": "L1", "seq": 9})
        self.assertEqual(st, 404)
        self.assertEqual(tcp(srv.port, tok, "POST", "/m/register", reg_body(B, "/w/beta"))[0], 200)
        reader = StreamReader(client.stream(B, "L1", state_dir=d))
        self.addCleanup(reader._it.close)
        self.assertTrue(wait_for(lambda: reader.messages(), 3))
        got = reader.messages()[0]
        self.assertEqual((got["id"], got["text"]), (r["message_id"], "survive"))
        tcp(srv.port, tok, "POST", "/m/delivery", {"session_id": B, "load_id": "L1", "seq": 10, "message_id": got["id"], "fate": "taken"})
        n = len(reader.items)
        self.assertTrue(wait_for(lambda: len(reader.items) >= n + 2, 3))  # more pings, no re-hand
        self.assertEqual(len(reader.messages()), 1)


class ProcessTest(unittest.TestCase):
    """The server as a separate process: single instance, signals, detach."""

    def test_spawned_second_run_already_running_and_shutdown(self):
        d = helpers.tmpdir(self)
        p = helpers.spawn(d)
        self.addCleanup(helpers.kill, p)
        self.assertTrue(wait_for(lambda: (d / "daemon.json").exists(), 10))
        info = json.loads((d / "daemon.json").read_text())
        self.assertEqual(info["pid"], p.pid)
        # listeners are bound by the time daemon.json exists
        tok = (d / "token").read_text().strip()
        self.assertEqual(tcp(info["port"], tok, "POST", "/m/heartbeat", {"session_id": A, "load_id": "x", "seq": 1})[0], 404)
        self.assertEqual(client.call("GET", "/status", state_dir=d)["pid"], p.pid)

        p2 = helpers.spawn(d)
        self.addCleanup(helpers.kill, p2)
        self.assertEqual(p2.wait(10), 0)
        self.assertIn(b"already running", p2.stderr.read())

        self.assertEqual(client.call("POST", "/shutdown", {}, state_dir=d), {})
        self.assertEqual(p.wait(10), 0)
        self.assertFalse((d / "daemon.json").exists())
        self.assertFalse((d / "daemon.sock").exists())

    def test_sigterm_cleans_up(self):
        d = helpers.tmpdir(self)
        p = helpers.spawn(d)
        self.addCleanup(helpers.kill, p)
        self.assertTrue(wait_for(lambda: (d / "daemon.json").exists(), 10))
        p.terminate()
        self.assertEqual(p.wait(10), 0)
        self.assertFalse((d / "daemon.json").exists())
        self.assertFalse((d / "daemon.sock").exists())

    def test_lock_held_but_silent_fails(self):
        import fcntl

        d = helpers.tmpdir(self)
        d.mkdir(parents=True)
        fd = os.open(str(d / "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = helpers.spawn(d, lock_wait=0.5)
        self.addCleanup(helpers.kill, p)
        self.assertEqual(p.wait(10), 1)
        self.assertIn(b"does not answer", p.stderr.read())

    def test_lock_freed_while_waiting_is_taken(self):
        import fcntl

        d = helpers.tmpdir(self)
        d.mkdir(parents=True)
        fd = os.open(str(d / "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = helpers.spawn(d, lock_wait=5.0)
        self.addCleanup(helpers.kill, p)
        time.sleep(0.5)
        os.close(fd)
        self.assertTrue(wait_for(lambda: (d / "daemon.json").exists(), 5))

    def test_takeover_replaces_a_running_server(self):
        # launchd's instance must own the server: a detached one a client started while launchd restarted
        # it is asked to stop, else launchd's instance exits 0 and launchd stops tracking the server
        d = helpers.tmpdir(self)
        old = server.detach(d)
        self.addCleanup(helpers.kill_pid, old)
        p = helpers.spawn(d, takeover=True)
        self.addCleanup(helpers.kill, p)
        self.assertTrue(wait_for(lambda: (client.ping(d) or {}).get("pid") == p.pid, 10))
        self.assertTrue(wait_for(lambda: not _alive(old), 5))
        self.assertIn("asked the running server", (d / "daemon.log").read_text())

    def test_without_takeover_a_second_server_leaves(self):
        d = helpers.tmpdir(self)
        old = server.detach(d)
        self.addCleanup(helpers.kill_pid, old)
        p = helpers.spawn(d)
        self.addCleanup(helpers.kill, p)
        self.assertEqual(p.wait(10), 0)
        self.assertEqual(client.ping(d)["pid"], old)

    def test_detach_and_ensure_running(self):
        d = helpers.tmpdir(self)
        pid = server.detach(d)
        self.addCleanup(helpers.kill_pid, pid)
        st = client.call("GET", "/status", state_dir=d)
        self.assertEqual(st["pid"], pid)
        self.assertNotEqual(os.getsid(pid), os.getsid(0))  # its own session (setsid)
        self.assertNotEqual(os.getpgid(pid), os.getpgid(0))
        self.assertEqual(client.ensure_running(state_dir=d)["pid"], pid)
        log = (d / "daemon.log").read_text()
        self.assertIn("listening", log)
        self.assertNotIn((d / "token").read_text().strip(), log)

    def test_ensure_running_starts_one(self):
        d = helpers.tmpdir(self)
        with self.assertRaises(client.NotRunning):
            client.call("GET", "/status", state_dir=d)
        st = client.ensure_running(state_dir=d)
        self.addCleanup(helpers.kill_pid, st["pid"])
        self.assertEqual(client.call("GET", "/status", state_dir=d)["pid"], st["pid"])


class CliTests(unittest.TestCase):
    """bin/mailbox end to end against a server spawned under a temp MAILBOX_HOME."""

    BIN = str(Path(helpers.PKG).parent / "bin" / "mailbox")

    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.addCleanup(self.stop_server)

    def stop_server(self):
        st = client.ping(self.dir)
        if st:
            helpers.kill_pid(st["pid"])

    def mb(self, *args):
        import subprocess
        import sys

        env = dict(os.environ, MAILBOX_HOME=str(self.dir))
        r = subprocess.run([sys.executable, self.BIN] + list(args), env=env, capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def register(self, sid, cwd, **kw):
        token = (self.dir / "token").read_text().strip()
        port = client.call("GET", "/status", state_dir=self.dir)["port"]
        st, r = tcp(port, token, "POST", "/m/register", reg_body(sid, cwd, **kw))
        self.assertEqual(st, 200, r)
        return r["name"]

    def test_version(self):
        self.assertEqual(self.mb("--version"), (0, "mailbox %s\n" % VERSION, ""))

    def test_usage_exit_2(self):
        self.assertEqual(self.mb()[0], 2)
        self.assertEqual(self.mb("send", "x")[0], 2)
        self.assertEqual(self.mb("bogus")[0], 2)

    def test_client_command_starts_server(self):
        self.assertIsNone(client.ping(self.dir))
        rc, out, err = self.mb("status")
        self.assertEqual(rc, 0, err)
        st = client.ping(self.dir)
        self.assertIsNotNone(st)
        for word in ("pid: %d" % st["pid"], "version: " + VERSION, "protocol: %d" % PROTOCOL, "port: %d" % st["port"], "sessions: 0"):
            self.assertIn(word, out)

    def test_send_queued_and_stream(self):
        self.mb("status")
        name = self.register(A, "/tmp/a", title="Hello")
        stream = client.stream(A, "L1", state_dir=self.dir)
        self.addCleanup(stream.close)
        rd = StreamReader(stream)
        rc, out, err = self.mb("send", name, "hi", "there")
        self.assertEqual(rc, 0, err)
        self.assertRegex(out, r"^queued for %s \([^)]+\)\n" % name)
        self.assertTrue(wait_for(lambda: rd.messages()))
        self.assertEqual(rd.messages()[0]["text"], "hi there")

    def test_send_unknown_exit_1_lists_live(self):
        self.mb("status")
        name = self.register(A, "/tmp/a")
        rc, out, err = self.mb("send", "nobody", "hi")
        self.assertEqual(rc, 1)
        self.assertIn(name, err)

    def test_ls_columns_and_offline(self):
        self.mb("status")
        name = self.register(A, "/tmp/a", title="T1")
        rc, out, _ = self.mb("ls")
        self.assertEqual(out.splitlines()[0].split(), ["NAME", "HARNESS", "ACTIVITY"])
        self.assertIn(name, out)
        self.assertIn("idle", out)
        rc, out, _ = self.mb("ls", "-l")
        self.assertEqual(out.splitlines()[0].split(), ["NAME", "HARNESS", "ACTIVITY", "FOLDER", "TITLE", "TAGS", "ALSO"])
        self.assertIn("T1", out)
        self.assertIn("/tmp/a", out)

    def test_ls_shows_offline(self):
        import io
        from unittest import mock

        from localmail import cli

        view = {"name": "x", "harness": "codex", "activity": "idle", "live": False, "tags": {}, "cwd": "/c", "title": None}
        out = io.StringIO()
        with mock.patch.object(client, "ensure_running"), mock.patch.object(client, "call", return_value={"sessions": [view]}):
            self.assertEqual(cli.main(["ls"], out=out), 0)
        self.assertEqual(out.getvalue().splitlines()[1].split(), ["x", "codex", "offline"])

    def test_name_tag_and_ls_filter(self):
        self.mb("status")
        name = self.register(A, "/tmp/a")
        self.register(B, "/tmp/b")
        rc, out, err = self.mb("name", name, "alpha")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.mb("tag", "alpha", "team=x", "k=v")
        self.assertEqual(rc, 0, err)
        rc, out, _ = self.mb("ls", "-l", "--tag", "team=x")
        self.assertIn("alpha", out)
        self.assertEqual(len(out.strip().splitlines()), 2)
        self.assertIn("k=v,team=x", out)
        self.assertEqual(self.mb("tag", "alpha", "oops")[0], 2)
        self.assertEqual(self.mb("name", "nobody", "z")[0], 1)

    def test_stream_stale_load_exits_nonzero(self):
        self.mb("status")
        self.register(A, "/tmp/a", load="L2")
        rc, out, err = self.mb("stream", A, "--load", "L1")
        self.assertEqual(rc, 1)
        self.assertNotEqual(err, "")

    def test_stream_prints_ndjson_until_server_ends(self):
        self.mb("status")
        self.register(A, "/tmp/a")
        import subprocess
        import sys

        env = dict(os.environ, MAILBOX_HOME=str(self.dir))
        p = subprocess.Popen([sys.executable, self.BIN, "stream", A, "--load", "L1"], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        self.addCleanup(p.stdout.close)
        first = json.loads(p.stdout.readline())  # a ping arrives at once, flushed
        self.assertEqual(first["type"], "ping")
        client.call("POST", "/shutdown", {}, state_dir=self.dir)
        self.assertEqual(p.wait(10), 0)

    def test_daemon_under_launchd_takes_over(self):
        seen = []
        with mock.patch.object(server, "run", lambda sd, **kw: seen.append(kw) or 0):
            with mock.patch.dict(os.environ, {"XPC_SERVICE_NAME": "local.mailbox"}):
                self.assertEqual(cli.main(["daemon"], state_dir=self.dir), 0)
            with mock.patch.dict(os.environ, {"XPC_SERVICE_NAME": "0"}):
                self.assertEqual(cli.main(["daemon"], state_dir=self.dir), 0)
        self.assertEqual([k.get("takeover") for k in seen], [True, False])

    def test_daemon_stop_and_detach(self):
        rc, out, err = self.mb("daemon", "--detach")
        self.assertEqual(rc, 0, err)
        self.assertIsNotNone(client.ping(self.dir))
        self.assertIn("listening", self.mb("daemon", "--log")[1])
        self.assertEqual(self.mb("daemon", "stop")[0], 0)
        self.assertTrue(wait_for(lambda: client.ping(self.dir) is None))
        self.assertEqual(self.mb("daemon", "stop")[0], 0)  # idempotent


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie child of this process still answers kill(0)
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return True


if __name__ == "__main__":
    unittest.main()
