"""MCP for Codex (POST /mcp, the `mailbox mcp` bridge) and hook-registered Codex (POST /hook/codex, `mailbox hook`)."""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from localmail import client, hook, mcp, server
from localmail.messages import Party

from . import helpers
from .fakecodex import FakeCodex
from .helpers import wait_for
from .test_codex import FAST

C1 = "cccccccc-0000-4000-8000-0000000000c1"
H1 = "dddddddd-0000-4000-8000-0000000000d1"
BIN = str(Path(helpers.PKG).parent / "bin" / "mailbox")


def sleeper():
    p = subprocess.Popen(["sleep", "60"])
    return p


class Tools(unittest.TestCase):
    def test_four_tools(self):
        self.assertEqual([t["name"] for t in mcp.TOOLS], ["sessions", "send", "name", "tag"])
        send = next(t for t in mcp.TOOLS if t["name"] == "send")
        self.assertEqual(send["inputSchema"]["required"], ["to", "text"])
        self.assertEqual(next(t for t in mcp.TOOLS if t["name"] == "name")["inputSchema"]["required"], ["name"])
        self.assertEqual(next(t for t in mcp.TOOLS if t["name"] == "tag")["inputSchema"]["required"], ["tags"])

    def test_local_answers(self):
        init = mcp.local_answer({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(init["result"]["serverInfo"]["name"], "mailbox")
        self.assertIn("tools", init["result"]["capabilities"])
        tl = mcp.local_answer({"jsonrpc": "2.0", "id": "x", "method": "tools/list"})
        self.assertEqual([t["name"] for t in tl["result"]["tools"]], ["sessions", "send", "name", "tag"])
        self.assertEqual(mcp.local_answer({"jsonrpc": "2.0", "id": 2, "method": "ping"}), {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertIsNone(mcp.local_answer({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {}}))
        self.assertIsNone(mcp.local_answer({"jsonrpc": "2.0", "method": "ping"}))  # a notification


class Base(unittest.TestCase):
    """A server in this process with the Codex adapter on a fake app-server; alice is a Claude session with a stream."""

    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.dir.mkdir(parents=True)
        self.sock = str(self.dir / "codex.sock")
        self.fake = FakeCodex(self.sock).start()
        self.addCleanup(self.fake.stop)
        self.srv = server.Server(self.dir, log=True, tick_interval=0.1, codex_socket=self.sock, codex_opts=FAST)
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self.reg = self.srv.registry
        self.reg.register(C1, "claude-code", "/w/alice", load_id="L1")
        self.alice = client.stream(C1, "L1", state_dir=self.dir)
        self.addCleanup(self.alice.close)
        self.assertEqual(next(self.alice)["type"], "ping")
        self.inbox = helpers.StreamReader(self.alice)

    def rpc(self, method, params=None, id=1, thread=None, session=None):
        msg = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None or thread is not None or session is not None:
            params = dict(params or {})
            meta = {}
            if thread is not None:
                meta["threadId"] = thread
            if session is not None:
                meta["sessionId"] = session
            if meta:
                params["_meta"] = meta
            msg["params"] = params
        return client.call("POST", "/mcp", msg, state_dir=self.dir)

    def call(self, tool, args, thread, **kw):
        r = self.rpc("tools/call", {"name": tool, "arguments": args}, thread=thread, **kw)
        self.assertNotIn("error", r, r)
        return r["result"]

    def hook(self, event, tid=H1, cwd="/w/delta", pid=None):
        return client.call("POST", "/hook/codex", {"event": event, "thread_id": tid, "cwd": cwd, "pid": pid}, state_dir=self.dir)

    def follow(self, cwd="/w/bob"):
        tid = self.fake.create_thread(cwd=cwd)
        self.assertTrue(wait_for(lambda: self.reg.get(tid)))
        return tid


class McpRoute(Base):
    def test_initialize_list_ping(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        r = self.rpc("tools/list", id=2)
        self.assertEqual(r["id"], 2)
        self.assertEqual([t["name"] for t in r["result"]["tools"]], ["sessions", "send", "name", "tag"])
        self.assertEqual(self.rpc("ping", id=3)["result"], {})

    def test_notification_is_202_without_body(self):
        body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        raw = helpers.unix_raw(
            self.dir / "daemon.sock",
            b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body),
        )
        head, _, rest = raw.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 202"), raw)
        self.assertEqual(rest, b"")

    def test_unknown_method_and_bad_request(self):
        self.assertEqual(self.rpc("resources/list")["error"]["code"], -32601)
        r = client.call("POST", "/mcp", {"id": 1, "method": 5}, state_dir=self.dir)
        self.assertEqual(r["error"]["code"], -32600)

    def test_unknown_thread_id_is_a_jsonrpc_error(self):
        r = self.rpc("tools/call", {"name": "sessions", "arguments": {}}, thread="ffffffff-0000-4000-8000-000000000000")
        self.assertEqual(r["error"]["code"], -32602)
        self.assertIn("ffffffff-0000-4000-8000-000000000000", r["error"]["message"])
        r = self.rpc("tools/call", {"name": "sessions", "arguments": {}})  # no _meta at all
        self.assertEqual(r["error"]["code"], -32602)
        # a Claude Code session is not a Codex caller
        r = self.rpc("tools/call", {"name": "sessions", "arguments": {}}, thread=C1)
        self.assertEqual(r["error"]["code"], -32602)

    def test_ended_thread_is_refused(self):
        self.hook("SessionStart")
        self.hook("SessionEnd")
        r = self.rpc("tools/call", {"name": "sessions", "arguments": {}}, thread=H1)
        self.assertEqual(r["error"]["code"], -32602)

    def test_send_from_followed_thread_is_the_reply(self):
        tid = self.follow()
        results = []

        def go(t, turn_id, params):
            results.append(self.call("send", {"to": "alice", "text": "answered by tool"}, thread=t))
            self.fake.agent_message(t, "final words that must not go back")
            self.fake.complete_turn(t)

        self.fake.on_turn_start = go
        m, _ = self.srv.store.send(Party(C1, "alice", "claude-code"), tid, "question?", "message")
        self.assertTrue(wait_for(lambda: self.srv.store.get(m.id) and self.srv.store.get(m.id).state == "taken"))
        self.assertTrue(wait_for(lambda: self.inbox.messages()))
        time.sleep(0.4)  # the turn has ended: nothing more may come
        got = self.inbox.messages()
        self.assertEqual(len(got), 1, got)
        self.assertEqual((got[0]["kind"], got[0]["text"], got[0]["from"]["name"]), ("reply", "answered by tool", "bob"))
        self.assertEqual(got[0]["from"]["harness"], "codex")
        self.assertFalse(results[0]["isError"])
        self.assertIn("replied to alice", results[0]["content"][0]["text"])

    def test_send_without_pending_reply_is_a_message(self):
        tid = self.follow()
        r = self.call("send", {"to": "alice", "text": "hello first"}, thread=tid)
        self.assertFalse(r["isError"])
        self.assertIn("sent to alice", r["content"][0]["text"])
        self.assertTrue(wait_for(lambda: self.inbox.messages()))
        self.assertEqual(self.inbox.messages()[0]["kind"], "message")

    def test_send_failures_are_tool_errors(self):
        tid = self.follow()
        r = self.call("send", {"to": "nobody", "text": "hi"}, thread=tid)
        self.assertTrue(r["isError"])
        self.assertIn("no session named nobody", r["content"][0]["text"])
        r = self.call("send", {"to": "alice", "text": " "}, thread=tid)
        self.assertTrue(r["isError"])
        r = self.call("send", {"to": "alice"}, thread=tid)
        self.assertTrue(r["isError"])
        self.assertIn("text", r["content"][0]["text"])
        r = self.call("nope", {}, thread=tid)
        self.assertTrue(r["isError"])

    def test_sessions_name_tag(self):
        tid = self.follow()
        r = self.call("sessions", {}, thread=tid)
        text = r["content"][0]["text"]
        self.assertIn("alice", text)
        self.assertIn("bob  codex", text)
        self.assertIn("(this session)", text)
        r = self.call("name", {"name": "builder"}, thread=tid)
        self.assertEqual(r["content"][0]["text"], "named builder")
        self.assertEqual(self.reg.get(tid).name, "builder")
        r = self.call("name", {"name": "two words"}, thread=tid)
        self.assertTrue(r["isError"])
        r = self.call("tag", {"tags": {"team": "jsf"}}, thread=tid)
        self.assertEqual(r["content"][0]["text"], "builder: team=jsf")
        r = self.call("tag", {"tags": ["x"]}, thread=tid)
        self.assertTrue(r["isError"])

    def test_hooked_caller_sends_but_cannot_receive(self):
        self.hook("SessionStart")
        r = self.call("send", {"to": "alice", "text": "from the terminal"}, thread=H1)
        self.assertFalse(r["isError"], r)
        self.assertTrue(wait_for(lambda: self.inbox.messages()))
        got = self.inbox.messages()[0]
        self.assertEqual((got["kind"], got["from"]["name"], got["from"]["harness"]), ("message", "delta", "codex-hooked"))
        with self.assertRaises(client.ClientError) as cm:
            client.call("POST", "/send", {"to": "delta", "text": "hi"}, state_dir=self.dir)
        self.assertIn("cannot reach it", str(cm.exception))

    def test_session_id_identifies_a_subagent_thread(self):
        self.hook("SessionStart")
        r = self.call("sessions", {}, thread="eeeeeeee-0000-4000-8000-0000000000e1", session=H1)
        self.assertIn("delta", r["content"][0]["text"])


class HookRoute(Base):
    def test_session_start_registers_hooked_live_while_pid_alive_then_ended(self):
        p = sleeper()
        self.addCleanup(helpers.kill, p)
        r = self.hook("SessionStart", pid=p.pid)
        self.assertEqual(r, {"name": "delta", "harness": "codex-hooked"})
        s = self.reg.get(H1)
        self.assertEqual((s.harness, s.cwd, s.pid, s.activity), ("codex-hooked", "/w/delta", p.pid, "idle"))
        s.last_seen -= 100  # no heartbeat: only the pid keeps it live
        time.sleep(0.3)  # a few ticks
        self.assertFalse(self.reg.get(H1).ended)
        self.assertTrue(self.reg.is_live(self.reg.get(H1)))
        p.kill()
        p.wait()
        self.assertTrue(wait_for(lambda: self.reg.get(H1).ended, 3))

    def test_events_set_activity_and_session_end_ends(self):
        self.hook("SessionStart", pid=os.getpid())
        self.hook("UserPromptSubmit", pid=os.getpid())
        self.assertEqual(self.reg.get(H1).activity, "running")
        self.hook("Stop", pid=os.getpid())
        self.assertEqual(self.reg.get(H1).activity, "idle")
        self.assertEqual(self.hook("SessionEnd", pid=os.getpid()), {"name": "delta", "harness": "codex-hooked"})
        self.assertTrue(self.reg.get(H1).ended)
        self.assertEqual(self.hook("SessionEnd", tid="ffffffff-0000-4000-8000-000000000000"), {})

    def test_any_event_registers_an_unknown_thread(self):
        # e.g. the server restarted in the middle of a session
        r = self.hook("UserPromptSubmit", pid=os.getpid())
        self.assertEqual(r["harness"], "codex-hooked")
        self.assertEqual(self.reg.get(H1).activity, "running")

    def test_bad_requests(self):
        for body in (
            {"event": "PreToolUse", "thread_id": H1, "cwd": "/w", "pid": 1},
            {"event": "SessionStart", "thread_id": "", "cwd": "/w", "pid": 1},
            {"event": "SessionStart", "thread_id": H1, "cwd": "/w", "pid": "1"},
        ):
            with self.assertRaises(client.ClientError) as cm:
                client.call("POST", "/hook/codex", body, state_dir=self.dir)
            self.assertEqual(cm.exception.status, 400, body)
        with self.assertRaises(client.ClientError) as cm:
            client.call("GET", "/hook/codex", state_dir=self.dir)
        self.assertEqual(cm.exception.status, 405)

    def test_hook_for_followed_thread_only_updates_activity(self):
        tid = self.follow()
        before = self.reg.get(tid)
        r = self.hook("UserPromptSubmit", tid=tid, cwd="/elsewhere", pid=os.getpid())
        self.assertEqual(r, {"name": "bob", "harness": "codex"})
        s = self.reg.get(tid)
        self.assertEqual((s.harness, s.cwd, s.pid, s.activity), ("codex", before.cwd, None, "running"))
        self.hook("Stop", tid=tid, pid=os.getpid())
        self.assertEqual(self.reg.get(tid).activity, "idle")
        self.hook("SessionEnd", tid=tid, pid=os.getpid())
        self.assertFalse(self.reg.get(tid).ended)  # the adapter stays the source of truth
        self.hook("SessionStart", tid=tid, pid=os.getpid())
        self.assertEqual(self.reg.get(tid).harness, "codex")

    def test_adapter_takes_over_a_hooked_daemon_thread(self):
        tid = "aaaaaaaa-1111-4000-8000-000000000001"
        self.hook("SessionStart", tid=tid, cwd="/w/late", pid=os.getpid())
        self.assertEqual(self.reg.get(tid).harness, "codex-hooked")
        self.fake.create_thread(thread_id=tid, cwd="/w/late")
        self.assertTrue(wait_for(lambda: self.reg.get(tid).harness == "codex"))
        self.srv.store.send(Party(C1, "alice", "claude-code"), tid, "now reachable", "message")


class FindCodexPid(unittest.TestCase):
    def test_walks_up_to_the_first_codex(self):
        table = {
            50: (40, "/usr/bin/python3"),
            40: (30, "/bin/sh"),
            30: (20, "/Users/x/.codex/packages/standalone/releases/0.172.0/bin/codex"),
            20: (10, "codex"),
            10: (1, "/sbin/launchd"),
        }
        self.assertEqual(hook.find_codex_pid(50, ps=table.get), 30)
        self.assertIsNone(hook.find_codex_pid(40, ps={40: (1, "/bin/sh")}.get))
        self.assertIsNone(hook.find_codex_pid(40, ps={}.get))
        # codex-code-mode-host and friends are not codex
        self.assertIsNone(hook.find_codex_pid(5, ps={5: (1, "/x/bin/codex-code-mode-host")}.get))
        loop = {7: (8, "sh"), 8: (7, "sh")}
        self.assertIsNone(hook.find_codex_pid(7, ps=loop.get))

    def test_real_ps(self):
        info = hook.ps_parent(os.getpid())
        self.assertEqual(info[0], os.getppid())
        self.assertIn("python", os.path.basename(info[1]).lower())
        self.assertIsNone(hook.ps_parent(99999999))


class HookCli(unittest.TestCase):
    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.addCleanup(self.stop_server)

    def stop_server(self):
        st = client.ping(self.dir)
        if st:
            helpers.kill_pid(st["pid"])

    def env(self):
        return dict(os.environ, MAILBOX_HOME=str(self.dir))

    def run_hook(self, event, payload, timeout=10):
        t = time.monotonic()
        r = subprocess.run(
            [sys.executable, BIN, "hook", "codex", event],
            input=payload if isinstance(payload, str) else json.dumps(payload),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return r, time.monotonic() - t

    def test_registers_with_the_codex_pid(self):
        srv = server.Server(self.dir, log=True)
        srv.start()
        self.addCleanup(srv.stop)
        bindir = self.dir.parent / "fakebin"
        bindir.mkdir()
        os.symlink("/bin/bash", str(bindir / "codex"))
        payload = self.dir.parent / "payload.json"
        payload.write_text(
            json.dumps(
                {
                    "session_id": H1,
                    "hook_event_name": "SessionStart",
                    "cwd": "/w/delta",
                    "source": "startup",
                    "model": "gpt",
                    "permission_mode": "default",
                    "transcript_path": None,
                }
            )
        )
        # codex -> sh -c "<hook command>" -> python: like Codex running a command hook
        script = "/bin/sh -c '%s %s hook codex SessionStart < %s'; true" % (sys.executable, BIN, payload)
        p = subprocess.Popen([str(bindir / "codex"), "-c", script], env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(out, b"")  # nothing on stdout: Codex reads it
        s = srv.registry.get(H1)
        self.assertIsNotNone(s)
        self.assertEqual((s.harness, s.cwd, s.pid), ("codex-hooked", "/w/delta", p.pid))

    def test_always_exit_0_quickly(self):
        srv = server.Server(self.dir, log=True)
        srv.start()
        self.addCleanup(srv.stop)
        for event, payload in (
            ("SessionStart", "not json"),
            ("SessionStart", {"cwd": "/w"}),  # no session id
            ("PreToolUse", {"session_id": H1, "cwd": "/w"}),
            ("Stop", {"session_id": H1, "cwd": "/w", "hook_event_name": "Stop"}),
        ):
            r, took = self.run_hook(event, payload)
            self.assertEqual((r.returncode, r.stdout), (0, ""), (event, r.stderr))
            self.assertLess(took, 2.5)
        # the Stop above registered it: any event does (no codex ancestor here, so no pid)
        self.assertEqual(srv.registry.get(H1).pid, None)

    def test_session_end_without_server_starts_nothing(self):
        r, took = self.run_hook("SessionEnd", {"session_id": H1, "cwd": "/w", "hook_event_name": "SessionEnd"})
        self.assertEqual(r.returncode, 0)
        self.assertLess(took, 2.5)
        self.assertIsNone(client.ping(self.dir))

    def test_session_start_without_server_starts_one(self):
        r, took = self.run_hook("SessionStart", {"session_id": H1, "cwd": "/w/delta", "hook_event_name": "SessionStart"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(took, 3.0)
        self.assertTrue(wait_for(lambda: client.ping(self.dir), 10))
        # registered by the hook (or, when the server came up after the budget, at the next event)
        names = lambda: [s["name"] for s in client.call("GET", "/sessions", state_dir=self.dir)["sessions"]]
        if "delta" not in names():
            self.run_hook("UserPromptSubmit", {"session_id": H1, "cwd": "/w/delta"})
        self.assertIn("delta", names())


class Bridge(unittest.TestCase):
    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.addCleanup(self.stop_server)
        self.p = subprocess.Popen(
            [sys.executable, BIN, "mcp"],
            env=dict(os.environ, MAILBOX_HOME=str(self.dir)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(helpers.kill, self.p)
        self.addCleanup(lambda: self.p.stdin.closed or self.p.stdin.close())

    def stop_server(self):
        st = client.ping(self.dir)
        if st:
            helpers.kill_pid(st["pid"])

    def ask(self, msg):
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()

    def answer(self):
        line = self.p.stdout.readline()
        self.assertTrue(line, self.p.stderr.read() if self.p.poll() is not None else "no answer")
        return json.loads(line)

    def test_answers_itself_then_forwards_starting_the_server(self):
        self.ask({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(self.answer()["result"]["serverInfo"]["name"], "mailbox")
        self.ask({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.ask({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(self.answer()["result"]["tools"]), 4)
        self.ask({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(self.answer(), {"jsonrpc": "2.0", "id": 3, "result": {}})
        self.assertIsNone(client.ping(self.dir))  # none of that needed the server
        self.p.stdin.write(b"{not json\n")
        self.p.stdin.flush()
        self.assertEqual(self.answer()["error"]["code"], -32700)
        self.ask(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "sessions", "arguments": {}, "_meta": {"threadId": H1}},
            }
        )
        r = self.answer()
        self.assertEqual((r["id"], r["error"]["code"]), (4, -32602))  # forwarded: the server does not know H1
        self.assertIsNotNone(client.ping(self.dir))
        client.call("POST", "/hook/codex", {"event": "SessionStart", "thread_id": H1, "cwd": "/w/delta", "pid": os.getpid()}, state_dir=self.dir)
        self.ask({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "sessions", "arguments": {}, "_meta": {"threadId": H1}}})
        r = self.answer()
        self.assertIn("delta", r["result"]["content"][0]["text"])
        self.p.stdin.close()
        self.assertEqual(self.p.wait(5), 0)


if __name__ == "__main__":
    unittest.main()
