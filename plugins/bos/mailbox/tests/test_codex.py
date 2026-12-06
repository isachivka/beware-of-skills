"""Codex adapter against FakeCodex: following threads, delivery, replies, unsubscribe, reconnect, steer."""
import json
import os
import threading
import time
import unittest
from pathlib import Path

from localmail import client, codex, frames, server
from localmail.messages import MessageStore, Party
from localmail.registry import Registry

from . import helpers
from .fakecodex import FakeCodex
from .helpers import wait_for

C1 = "cccccccc-0000-4000-8000-0000000000c1"
FAST = dict(
    poll=0.05,
    fast_polls=3,
    slow_retry=0.4,
    free_after=60.0,
    turn_timeout=5.0,
    retries=2,
    retry_delay=0.05,
    backoff=(0.05, 0.2),
)


class Base(unittest.TestCase):
    timings = {}

    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.dir.mkdir(parents=True)
        self.sock = str(self.dir / "codex.sock")
        self.fake = FakeCodex(self.sock).start()
        self.addCleanup(self.fake.stop)
        self.reg = Registry(self.dir, git_branch=lambda cwd: None)
        self.store = MessageStore(self.reg, self.dir)
        self.alice = self.reg.register(C1, "claude-code", "/w/alice")
        self.ad = None

    def start(self, **kw):
        opts = dict(FAST)
        opts.update(self.timings)
        opts.update(kw)
        self.ad = codex.CodexAdapter(self.reg, self.store, self.sock, **opts)
        t = threading.Thread(target=self.ad.run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(self.ad.stop)
        return self.ad

    def followed(self, tid, timeout=5.0):
        s = wait_for(lambda: self.reg.get(tid), timeout)
        self.assertIsNotNone(s, "thread %s not registered" % tid)
        return s

    def follow(self, **kw):
        tid = self.fake.create_thread(**kw)
        self.start()
        self.followed(tid)
        return tid

    def send(self, tid, text="ping?", sender=None, kind="message", now=False):
        if sender is None:
            sender = Party(C1, "alice", "claude-code")
        m, _ = self.store.send(sender, tid, text, kind, now=now)
        return m

    def reply(self, timeout=5.0):
        m = self.store.next(C1, timeout)
        if m is not None:
            self.store.report(C1, m.id, "taken")
        return m

    def answer_with(self, *msgs, complete=True):
        """on_turn_start script: agent messages (text, phase) then turn/completed."""

        def go(tid, turn_id, params):
            for text, phase in msgs:
                self.fake.agent_message(tid, text, phase)
            if complete:
                self.fake.complete_turn(tid)

        self.fake.on_turn_start = go

    def turn_starts(self):
        return self.fake.calls("turn/start")


class Follow(Base):
    def test_default_socket_path(self):
        self.assertEqual(codex.default_socket_path({"CODEX_CONTROL_SOCKET": "/x/y.sock", "CODEX_HOME": "/h"}), "/x/y.sock")
        self.assertEqual(
            codex.default_socket_path({"CODEX_HOME": "/h"}), "/h/app-server-control/app-server-control.sock"
        )
        self.assertEqual(
            codex.default_socket_path({}),
            str(Path.home() / ".codex" / "app-server-control" / "app-server-control.sock"),
        )

    def test_initializes_as_mailbox(self):
        self.start()
        init = self.fake.wait_call("initialize")[0]
        self.assertEqual(init["params"]["clientInfo"]["name"], "mailbox")
        self.fake.wait_call("initialized")
        self.fake.wait_connections(1)

    def test_follows_loaded_threads_with_cwd_from_resume(self):
        t1 = self.fake.create_thread(cwd="/w/one")
        self.start()
        s = self.followed(t1)
        self.assertEqual((s.harness, s.cwd, s.name), ("codex", "/w/one", "one"))
        self.assertTrue(self.reg.is_live(s))
        t2 = self.fake.create_thread(cwd="/w/two")  # appears later
        self.assertEqual(self.followed(t2).cwd, "/w/two")
        resumes = [c["params"]["threadId"] for c in self.fake.calls("thread/resume")]
        self.assertIn(t1, resumes)
        self.assertIn(t2, resumes)

    def test_fresh_thread_retried_then_registered_after_first_prompt(self):
        tid = self.fake.create_thread(cwd="/w/fresh", history=False)
        self.start()
        self.fake.wait_call("thread/resume", count=3, pred=lambda r: r["params"]["threadId"] == tid)
        self.assertIsNone(self.reg.get(tid))
        # after the fast polls it slows down to slow_retry
        time.sleep(0.3)
        n = len([r for r in self.fake.calls("thread/resume") if r["params"]["threadId"] == tid])
        self.assertLessEqual(n, 3 + 2)
        self.fake.start_turn(tid, "first prompt")  # status changes: retried at once
        s = self.followed(tid, timeout=0.3)
        self.assertEqual(s.cwd, "/w/fresh")

    def test_title_from_resume_and_name_updated(self):
        tid = self.fake.create_thread(cwd="/w/p", name="Fix the parser")
        self.start()
        s = self.followed(tid)
        self.assertEqual((s.title, s.name), ("Fix the parser", "fix-the-parser"))
        self.fake.set_name(tid, "Ship it")
        self.assertTrue(wait_for(lambda: self.reg.get(tid).name == "ship-it"))
        self.assertIn("fix-the-parser", self.reg.get(tid).aliases)
        # a name update without threadName changes nothing
        self.fake.broadcast("thread/name/updated", {"threadId": tid})
        time.sleep(0.1)
        self.assertEqual(self.reg.get(tid).name, "ship-it")

    def test_activity_from_status(self):
        tid = self.follow()
        self.fake.set_waiting(tid)
        self.assertTrue(wait_for(lambda: self.reg.get(tid).activity == "waiting"))
        self.fake.broadcast("thread/status/changed", {"threadId": tid, "status": {"type": "active", "activeFlags": []}})
        self.assertTrue(wait_for(lambda: self.reg.get(tid).activity == "running"))
        self.fake.broadcast("thread/status/changed", {"threadId": tid, "status": {"type": "idle"}})
        self.assertTrue(wait_for(lambda: self.reg.get(tid).activity == "idle"))

    def test_thread_closed_ends_session_and_drops_queue(self):
        tid = self.follow()
        self.fake.start_turn(tid)  # busy: the message stays queued
        m = self.send(tid)
        self.fake.close_thread(tid)
        self.assertTrue(wait_for(lambda: self.reg.get(tid).ended))
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "removed"))

    def test_session_stays_live_while_followed(self):
        tid = self.follow()
        first = self.reg.get(tid).last_seen
        self.assertTrue(wait_for(lambda: self.reg.get(tid).last_seen > first))


class Delivery(Base):
    def test_turn_start_with_client_id_and_reply(self):
        tid = self.follow(cwd="/w/bob")
        self.answer_with(("let me look", "commentary"), ("the answer", "final_answer"), ("one more note", "commentary"))
        m = self.send(tid, "what is it?")
        r = self.reply()
        self.assertIsNotNone(r)
        self.assertEqual((r.kind, r.text), ("reply", "the answer"))
        self.assertEqual((r.sender.id, r.sender.name, r.sender.harness), (tid, "bob", "codex"))
        call = self.turn_starts()[0]["params"]
        self.assertEqual(call["threadId"], tid)
        self.assertEqual(call["clientUserMessageId"], "mailbox-message-" + m.id)
        self.assertEqual(call["input"], [{"type": "text", "text": frames.frame_message("alice", "what is it?"), "text_elements": []}])
        self.assertEqual(self.store.get(m.id).state, "taken")

    def test_resumes_before_turn_start(self):
        tid = self.follow()
        self.answer_with(("ok", "final_answer"))
        self.send(tid)
        self.assertIsNotNone(self.reply())
        reqs = [r.get("method") for r in self.fake.requests]
        self.assertLess(reqs.index("thread/resume"), reqs.index("turn/start"))

    def test_null_phase_counts_as_answer(self):
        tid = self.follow()
        self.answer_with(("draft", "partial_answer"), ("final words", None), ("trailing", "commentary"))
        self.send(tid)
        self.assertEqual(self.reply().text, "final words")

    def test_blank_answer(self):
        tid = self.follow()
        self.answer_with(("only thinking", "commentary"), ("   ", "final_answer"))
        self.send(tid)
        self.assertEqual(self.reply().text, frames.EMPTY_ANSWER)

    def test_blank_last_answer_is_empty_even_after_a_draft(self):
        tid = self.follow()
        self.answer_with(("a draft", "partial_answer"), ("", "final_answer"))
        self.send(tid)
        self.assertEqual(self.reply().text, frames.EMPTY_ANSWER)

    def test_turn_completed_alone_frees_the_thread(self):
        tid = self.follow()
        self.fake.start_turn(tid)
        self.answer_with(("next", "final_answer"))
        self.send(tid)
        # the daemon reports the end of the person's turn without a status change
        with self.fake.lock:
            t = self.fake.thread(tid)
            turn, t.turn = t.turn, None
            t.status = {"type": "idle"}
        self.fake.subscribed_notify(tid, "turn/completed", {"threadId": tid, "turn": dict(turn, status="completed")})
        self.assertEqual(self.reply().text, "next")

    def test_answer_from_turn_completed_items(self):
        tid = self.follow()
        self.fake.complete_with_items = True
        self.answer_with(("from items", "final_answer"))
        self.send(tid)
        self.assertEqual(self.reply().text, "from items")

    def test_waits_while_busy(self):
        tid = self.follow()
        self.fake.start_turn(tid, "the person typed this")
        self.answer_with(("mine", "final_answer"))
        m = self.send(tid)
        time.sleep(0.3)
        self.assertEqual(self.turn_starts(), [])
        self.assertEqual(self.store.get(m.id).state, "at-session")
        self.fake.agent_message(tid, "answer to the person")
        self.fake.complete_turn(tid)
        r = self.reply()
        self.assertEqual(r.text, "mine")  # the person's turn is never claimed
        self.assertEqual(len(self.turn_starts()), 1)

    def test_waits_while_waiting_on_dialog(self):
        tid = self.follow()
        self.fake.start_turn(tid)
        self.fake.set_waiting(tid)
        self.send(tid)
        time.sleep(0.2)
        self.assertEqual(self.turn_starts(), [])

    def test_foreign_turns_never_claimed(self):
        tid = self.follow()
        # a prompt typed in the terminal, and one with someone else's client id
        self.fake.start_turn(tid, "typed")
        self.fake.agent_message(tid, "not for the mailbox")
        self.fake.complete_turn(tid)
        self.fake.start_turn(tid, "lar", client_id="lararium-1")
        self.fake.agent_message(tid, "not for the mailbox either")
        self.fake.complete_turn(tid)
        self.assertIsNone(self.reply(timeout=0.3))

    def test_two_messages_two_turns_two_replies(self):
        tid = self.follow()
        n = [0]

        def go(t, turn_id, params):
            n[0] += 1
            self.fake.agent_message(t, "answer %d" % n[0])
            self.fake.complete_turn(t)

        self.fake.on_turn_start = go
        self.send(tid, "one")
        self.send(tid, "two")
        self.assertEqual(self.reply().text, "answer 1")
        self.assertEqual(self.reply().text, "answer 2")

    def test_merged_turn_gets_notice(self):
        tid = self.follow()
        # the person's prompt races in just before ours: turn/start joins the running turn
        t = self.fake.thread(tid)
        with self.fake.lock:
            from .fakecodex import _turn

            t.turn = _turn("person-turn")
        self.fake._user_message(t, "person-turn", [{"type": "text", "text": "typed", "text_elements": []}], None)
        m = self.send(tid)
        self.fake.wait_call("turn/start")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.fake.agent_message(tid, "mixed answer")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, frames.MERGED_NOTICE)


class NoReply(Base):
    def test_no_reply_for_cli_message(self):
        tid = self.follow()
        self.answer_with(("hi cli", "final_answer"))
        m = self.send(tid, sender=Party(None, "mailbox", "cli"))
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.assertIsNone(self.reply(timeout=0.3))
        call = self.turn_starts()[0]["params"]
        self.assertEqual(call["input"][0]["text"], frames.frame_message("mailbox", "ping?"))

    def test_no_reply_for_reply(self):
        tid = self.follow()
        # tid asks alice; alice's reply is delivered to tid, and nothing goes back
        self.store.send(Party(tid, "x", "codex"), C1, "question", "message")
        self.reply()
        self.answer_with(("thanks", "final_answer"))
        m = self.send(tid, "the reply", kind="reply")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.assertEqual(self.turn_starts()[0]["params"]["input"][0]["text"], frames.frame_reply("alice", "the reply"))
        self.assertIsNone(self.reply(timeout=0.3))

    def test_no_reply_when_answered_through_mcp(self):
        tid = self.follow()

        def go(t, turn_id, params):
            mid = params["clientUserMessageId"][len("mailbox-message-"):]
            self.assertEqual([x.id for x in self.ad.awaiting_reply(t)], [mid])
            self.assertTrue(self.ad.mark_answered(t, mid))
            self.fake.agent_message(t, "said it already")
            self.fake.complete_turn(t)

        self.fake.on_turn_start = go
        m = self.send(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.assertIsNone(self.reply(timeout=0.3))
        self.assertFalse(self.ad.mark_answered(tid, "nope"))


class Errors(Base):
    def test_turn_start_retried_on_errors(self):
        tid = self.follow()
        self.answer_with(("ok", "final_answer"))
        self.fake.fail_next("turn/start", times=2)
        self.send(tid)
        self.assertEqual(self.reply().text, "ok")
        self.assertEqual(len(self.turn_starts()), 3)

    def test_refused_after_retries(self):
        tid = self.follow()
        self.fake.fail_next("turn/start", "thread exploded", times=3)
        m = self.send(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "refused"))
        self.assertIn("thread exploded", self.store.get(m.id).reason)
        self.assertEqual(len(self.turn_starts()), 3)

    def test_turn_timeout_frees_the_queue(self):
        tid = self.follow()
        self.ad.turn_timeout = 0.3
        self.fake.on_turn_start = None  # the turn runs past the timeout
        m1 = self.send(tid, "one")
        self.assertTrue(wait_for(lambda: self.store.get(m1.id).state == "taken"))
        time.sleep(0.5)
        self.assertIsNone(self.reply(timeout=0.1))
        self.fake.agent_message(tid, "late")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "late")  # I2: the answer of a long turn still goes back
        self.answer_with(("two done", "final_answer"))
        self.send(tid, "two")
        self.assertEqual(self.reply().text, "two done")


class LongTurn(Base):
    """I2: a turn longer than turn_timeout frees the worker but keeps watching for its answer."""

    def long_turn(self, cwd="/w/bob"):
        tid = self.follow(cwd=cwd)
        self.ad.turn_timeout = 0.3
        self.fake.on_turn_start = None
        m = self.send(tid, "big review")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        ts = self.ad._threads[tid]
        self.assertTrue(wait_for(lambda: not ts.delivering, 3), "worker still held by the long turn")
        self.assertTrue(any(d.detached for d in ts.deliveries.values()))
        return tid, m

    def test_answer_after_timeout_is_sent(self):
        tid, m = self.long_turn()
        self.fake.agent_message(tid, "finally done")
        self.fake.complete_turn(tid)
        r = self.reply()
        self.assertEqual((r.kind, r.text, r.sender.id), ("reply", "finally done", tid))
        self.assertTrue(wait_for(lambda: not self.ad._threads[tid].deliveries))

    def test_next_now_message_steers_while_the_long_turn_runs(self):
        tid, m = self.long_turn()
        m2 = self.send(tid, "urgent", now=True)  # the worker is free: it steers into the running turn
        self.fake.wait_call("turn/steer")
        self.assertTrue(wait_for(lambda: self.store.get(m2.id).state == "taken"))

    def test_answer_after_timeout_survives_reconnect(self):
        tid, m = self.long_turn()
        self.fake.stop()
        self.fake.agent_message(tid, "while away")
        self.fake.complete_turn(tid)
        fake2 = FakeCodex(self.sock)
        fake2.threads = self.fake.threads
        fake2.start()
        self.addCleanup(fake2.stop)
        self.assertEqual(self.reply().text, "while away")

    def test_thread_closed_before_completion_notifies_sender(self):
        tid, m = self.long_turn()
        self.fake.close_thread(tid)
        n = self.store.next(C1, 5)
        self.assertEqual((n.kind, n.notice), ("reply", True))
        self.assertEqual(n.text, "Not delivered to bob: the Codex turn ended without completing")

    def test_thread_closed_mid_turn_before_timeout_notifies_sender(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        m = self.send(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.fake.close_thread(tid)
        n = self.store.next(C1, 5)
        self.assertEqual(n.text, "Not delivered to bob: the Codex turn ended without completing")


class Notices(Base):
    """I1 on the Codex side: the sender is told when Codex never got the message."""

    def notice(self, timeout=5.0):
        n = self.store.next(C1, timeout)
        self.assertIsNotNone(n, "no notice for the sender")
        self.assertEqual((n.kind, n.notice, n.sender.name), ("reply", True, "mailbox"))
        return n.text

    def test_refused_after_retries_is_reported(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.fail_next("turn/start", "thread exploded", times=3)
        self.send(tid)
        self.assertEqual(self.notice(), "Not delivered to bob: codex did not take the message: thread exploded")

    def test_unconfirmed_delivery_is_reported(self):
        tid = self.follow(cwd="/w/bob")
        self.ad.turn_timeout = 0.3
        orig = self.fake._user_message
        self.fake._user_message = lambda t, turn_id, inp, cid: orig(t, turn_id, inp, None)  # our client id lost
        m = self.send(tid)
        self.assertEqual(self.notice(), "Not delivered to bob: codex did not confirm the delivery")
        self.assertEqual(self.store.get(m.id).state, "refused")

    def test_thread_closed_with_queued_message_is_reported(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.start_turn(tid)  # busy: the message stays queued
        self.send(tid)
        self.fake.close_thread(tid)
        self.assertEqual(self.notice(), "Not delivered to bob: session ended before delivery")


class Restart(Base):
    """I3: deliveries awaiting take or reply survive a server restart (persisted next to the thread's queue)."""

    def restart(self):
        self.ad.stop()
        self.reg = Registry(self.dir, git_branch=lambda cwd: None)
        self.store = MessageStore(self.reg, self.dir)
        self.store.load()
        self.alice = self.reg.register(C1, "claude-code", "/w/alice")
        self.start()

    def record(self, tid):
        data = json.loads((self.dir / "sessions" / (tid + ".json")).read_text())
        return data.get("deliveries", []), data.get("queue", [])

    def hide_items(self):
        """Codex takes the message, but its item notifications never reach us (we crash first)."""
        orig = self.fake.subscribed_notify
        hidden = {"on": True}

        def notify(tid, method, params):
            if hidden["on"] and method.startswith("item/"):
                return
            return orig(tid, method, params)

        self.fake.subscribed_notify = notify
        return hidden

    def user_items(self, tid, cid):
        t = self.fake.thread(tid)
        turns = list(t.turns) + ([t.turn] if t.turn else [])
        return [i for turn in turns for i in turn["items"] if i.get("type") == "userMessage" and i.get("clientId") == cid]

    def test_taken_turn_answers_after_restart(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        m = self.send(tid, "review")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        running = self.fake.running_turn_id(tid)
        self.restart()
        [rec] = self.record(tid)[0]
        self.assertEqual((rec["state"], rec["turn_id"], rec["message"]["id"]), ("taken", running, m.id))
        self.followed(tid)
        self.fake.agent_message(tid, "reviewed")
        self.fake.complete_turn(tid)
        r = self.reply()
        self.assertEqual((r.kind, r.text, r.sender.id), ("reply", "reviewed", tid))
        self.assertEqual(len(self.turn_starts()), 1)
        self.assertTrue(wait_for(lambda: self.record(tid)[0] == []))

    def test_turn_finished_while_down_answers_on_start(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        m = self.send(tid, "review")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.ad.stop()
        self.fake.agent_message(tid, "done while you restarted")
        self.fake.complete_turn(tid)
        self.restart()
        self.assertEqual(self.reply().text, "done while you restarted")
        self.assertEqual(len(self.turn_starts()), 1)

    def test_intent_sent_and_taken_by_codex_is_not_delivered_twice(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        hidden = self.hide_items()
        m = self.send(tid, "once only")
        self.fake.wait_call("turn/start")
        time.sleep(0.2)
        self.ad.stop()  # crashed between turn/start and the take
        recs, queue = self.record(tid)
        self.assertEqual([r["state"] for r in recs], ["intent-sent"])
        self.assertEqual([q["id"] for q in queue], [m.id])
        hidden["on"] = False
        self.restart()
        self.followed(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id) is not None and self.store.get(m.id).state == "taken"))
        self.assertTrue(wait_for(lambda: [r["state"] for r in self.record(tid)[0]] == ["taken"]))
        self.fake.agent_message(tid, "answered once")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "answered once")
        self.assertEqual(len(self.turn_starts()), 1)
        self.assertEqual(len(self.user_items(tid, "mailbox-message-" + m.id)), 1)

    def block_turn_start(self):
        """turn/start reaches the socket but codex never handles it (we crash while it is in flight)."""
        release = threading.Event()
        orig = self.fake._m_turn_start
        from .fakecodex import _RpcError

        def blocked(conn, params, after):
            release.wait(10)
            raise _RpcError(-32603, "never handled")

        self.fake._m_turn_start = blocked
        self.addCleanup(release.set)

        def restore():
            self.fake._m_turn_start = orig
            release.set()

        return restore

    def test_intent_sent_never_seen_is_delivered_after_restart(self):
        tid = self.follow(cwd="/w/bob")
        restore = self.block_turn_start()
        m = self.send(tid, "try again")
        self.fake.wait_call("turn/start")
        self.ad.stop()
        self.assertEqual([r["state"] for r in self.record(tid)[0]], ["intent-sent"])
        restore()
        self.answer_with(("second time lucky", "final_answer"))
        self.restart()
        self.assertEqual(self.reply().text, "second time lucky")
        self.assertEqual(len(self.turn_starts()), 2)
        self.assertEqual(len(self.user_items(tid, "mailbox-message-" + m.id)), 1)
        self.assertEqual(self.store.get(m.id).state, "taken")

    def test_lost_connection_mid_turn_start_redelivers_when_codex_never_saw_it(self):
        tid = self.follow(cwd="/w/bob")
        restore = self.block_turn_start()
        m = self.send(tid, "after reconnect")
        self.fake.wait_call("turn/start")
        self.answer_with(("made it", "final_answer"))
        self.fake.drop_connections()
        restore()
        self.assertEqual(self.reply().text, "made it")
        self.assertEqual(len(self.user_items(tid, "mailbox-message-" + m.id)), 1)

    def test_lost_connection_mid_turn_start_counts_as_taken_when_codex_saw_it(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        hidden = self.hide_items()
        m = self.send(tid, "seen")
        self.fake.wait_call("turn/start")
        time.sleep(0.2)
        orig_start = self.fake._m_turn_start
        self.fake._m_turn_start = lambda *a: (_ for _ in ()).throw(AssertionError("delivered twice"))
        self.fake.drop_connections()
        hidden["on"] = False
        # the answer of turn/start was lost with the connection: the resume with turns finds our item
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.fake.agent_message(tid, "seen it")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "seen it")
        self.fake._m_turn_start = orig_start

    def fail_first_resume(self, how):
        if how == "rpc":
            self.fake.fail_next("thread/resume", "daemon still starting")
            return
        orig = self.fake._m_thread_resume
        dropped = []

        def drop_once(conn, params, after):
            if not dropped:
                dropped.append(1)
                conn.drop()
                raise OSError("dropped")
            return orig(conn, params, after)

        self.fake._m_thread_resume = drop_once

    def taken_by_codex_then_first_resume_fails(self, how):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        hidden = self.hide_items()
        m = self.send(tid, "once only")
        self.fake.wait_call("turn/start")
        time.sleep(0.2)
        self.ad.stop()
        hidden["on"] = False
        n = len(self.fake.calls("thread/resume"))
        self.fail_first_resume(how)
        self.restart()
        self.fake.wait_call("thread/resume", count=n + 2)  # the failed one, then the one that settles
        self.assertTrue(wait_for(lambda: self.store.get(m.id) is not None and self.store.get(m.id).state == "taken"))
        self.fake.agent_message(tid, "answered once")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "answered once")
        time.sleep(0.3)
        self.assertEqual(len(self.turn_starts()), 1)
        self.assertEqual(len(self.user_items(tid, "mailbox-message-" + m.id)), 1)
        self.assertIsNone(self.reply(timeout=0.3))
        self.assertTrue(wait_for(lambda: not self.ad._threads[tid].deliveries))

    def never_seen_then_first_resume_fails(self, how):
        tid = self.follow(cwd="/w/bob")
        restore = self.block_turn_start()
        m = self.send(tid, "try again")
        self.fake.wait_call("turn/start")
        self.ad.stop()
        restore()
        self.answer_with(("delivered once", "final_answer"))
        self.fail_first_resume(how)
        self.restart()
        self.assertEqual(self.reply().text, "delivered once")
        time.sleep(0.3)
        self.assertEqual(len(self.turn_starts()), 2)  # the lost one before the restart, then exactly one
        self.assertEqual(len(self.user_items(tid, "mailbox-message-" + m.id)), 1)
        self.assertIsNone(self.reply(timeout=0.3))
        self.assertTrue(wait_for(lambda: not self.ad._threads[tid].deliveries))
        self.assertEqual(self.record(tid)[0], [])

    def test_first_resume_fails_codex_had_it(self):
        self.taken_by_codex_then_first_resume_fails("rpc")

    def test_first_resume_fails_codex_never_saw_it(self):
        self.never_seen_then_first_resume_fails("rpc")

    def test_first_resume_lost_connection_codex_had_it(self):
        self.taken_by_codex_then_first_resume_fails("drop")

    def test_first_resume_lost_connection_codex_never_saw_it(self):
        self.never_seen_then_first_resume_fails("drop")

    def test_records_of_a_thread_gone_while_down_notify_the_sender(self):
        tid = self.follow(cwd="/w/bob")
        self.fake.on_turn_start = None
        m = self.send(tid, "review")
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.ad.stop()
        self.fake.close_thread(tid)
        self.restart()
        n = self.store.next(C1, 5)
        self.assertEqual(n.text, "Not delivered to bob: the Codex turn ended without completing")
        self.assertTrue(wait_for(lambda: self.record(tid)[0] == []))


class Unsubscribe(Base):
    timings = {"free_after": 0.3}

    def test_unsubscribes_when_free_and_resubscribes_for_delivery(self):
        tid = self.follow()
        self.fake.wait_call("thread/unsubscribe", timeout=3)
        self.assertTrue(wait_for(lambda: self.fake.subscribers(tid) == []))
        self.assertFalse(self.reg.get(tid).ended)
        n = len(self.fake.calls("thread/resume"))
        self.answer_with(("back", "final_answer"))
        self.send(tid)
        self.assertEqual(self.reply().text, "back")
        self.assertGreater(len(self.fake.calls("thread/resume")), n)

    def test_unload_after_unsubscribe_ends_session(self):
        self.fake.unload_on_last_unsubscribe = True
        tid = self.follow(held=False)
        self.fake.wait_call("thread/unsubscribe", timeout=3)
        self.assertTrue(wait_for(lambda: self.reg.get(tid).ended))
        time.sleep(0.2)  # not followed again: the daemon no longer lists it
        self.assertTrue(self.reg.get(tid).ended)

    def test_message_arriving_as_the_poll_decides_blocks_unsubscribe(self):
        tid = self.follow()
        self.fake.on_turn_start = None
        sent = []
        touch = self.reg.touch

        def racing_touch(sid):
            # the poll has just judged the thread free; a message lands before it unsubscribes
            ts = self.ad._threads.get(sid)
            if not sent and ts is not None and ts.subscribed and time.monotonic() - ts.last_active >= 0.3:
                sent.append(self.send(tid))
            return touch(sid)

        self.reg.touch = racing_touch
        self.assertTrue(wait_for(lambda: sent, timeout=3))
        self.assertTrue(wait_for(lambda: self.store.get(sent[0].id).state == "taken"))
        self.assertEqual(self.fake.calls("thread/unsubscribe"), [])
        self.assertTrue(self.fake.subscribers(tid))
        self.fake.agent_message(tid, "answered")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "answered")

    def test_delivery_waits_for_an_unsubscribe_in_flight(self):
        tid = self.follow()
        entered, release = threading.Event(), threading.Event()
        orig = self.fake._m_thread_unsubscribe

        def slow(conn, params, after):
            entered.set()
            release.wait(5)
            return orig(conn, params, after)

        self.fake._m_thread_unsubscribe = slow
        self.assertTrue(entered.wait(3))
        self.answer_with(("after leaving", "final_answer"))
        self.send(tid)
        time.sleep(0.3)
        self.assertEqual(self.turn_starts(), [])
        release.set()
        self.assertEqual(self.reply().text, "after leaving")
        methods = [r.get("method") for r in self.fake.requests]
        u = methods.index("thread/unsubscribe")
        self.assertIn("thread/resume", methods[u:methods.index("turn/start")])

    def test_lost_resume_before_turn_start_is_retried(self):
        tid = self.follow()
        self.fake.wait_call("thread/unsubscribe", timeout=3)
        self.ad.free_after = 60.0
        orig = self.fake._m_thread_resume
        dropped = []

        def drop_once(conn, params, after):
            if not dropped:
                dropped.append(1)
                conn.drop()
                raise OSError("dropped")
            return orig(conn, params, after)

        self.fake._m_thread_resume = drop_once
        self.answer_with(("made it", "final_answer"))
        m = self.send(tid)
        self.assertEqual(self.reply().text, "made it")
        self.assertEqual(self.store.get(m.id).state, "taken")

    def test_not_unsubscribed_while_busy(self):
        tid = self.follow()
        self.fake.start_turn(tid)
        time.sleep(0.6)
        self.assertEqual(self.fake.calls("thread/unsubscribe"), [])


class Reconnect(Base):
    def test_reconnects_after_socket_loss(self):
        tid = self.follow()
        self.fake.drop_connections()
        self.assertTrue(wait_for(lambda: len(self.fake.handshakes) >= 2))
        self.fake.wait_connections(1)
        self.assertFalse(self.reg.get(tid).ended)
        self.answer_with(("still here", "final_answer"))
        self.send(tid)
        self.assertEqual(self.reply().text, "still here")

    def test_waits_for_missing_socket(self):
        self.fake.stop()
        self.start()
        time.sleep(0.3)
        self.fake = FakeCodex(self.sock).start()
        self.addCleanup(self.fake.stop)
        tid = self.fake.create_thread(cwd="/w/late")
        self.assertEqual(self.followed(tid).cwd, "/w/late")

    def test_sessions_of_lost_connection_ended_only_when_gone_after_reconnect(self):
        keep = self.fake.create_thread(cwd="/w/keep")
        gone = self.fake.create_thread(cwd="/w/gone")
        self.start()
        self.followed(keep)
        self.followed(gone)
        self.fake.stop()
        time.sleep(0.3)
        self.assertFalse(self.reg.get(gone).ended)
        fake2 = FakeCodex(self.sock)
        fake2.threads = {keep: self.fake.threads[keep]}
        fake2.start()
        self.addCleanup(fake2.stop)
        self.assertTrue(wait_for(lambda: self.reg.get(gone).ended))
        self.assertFalse(self.reg.get(keep).ended)

    def test_reply_survives_reconnect_mid_turn(self):
        tid = self.follow()
        self.fake.on_turn_start = None
        m = self.send(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.fake.drop_connections()
        self.assertTrue(wait_for(lambda: len(self.fake.handshakes) >= 2))
        self.fake.wait_connections(1)
        self.fake.wait_call("thread/resume", count=2, pred=lambda r: r["params"]["threadId"] == tid)
        time.sleep(0.1)
        self.fake.agent_message(tid, "after the gap")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "after the gap")

    def test_turn_finished_during_the_gap(self):
        tid = self.follow()
        self.fake.on_turn_start = None
        m = self.send(tid)
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.fake.stop()
        # the turn ends while nobody is connected (recorded in the thread's history)
        self.fake.agent_message(tid, "while you were away")
        self.fake.complete_turn(tid)
        fake2 = FakeCodex(self.sock)
        fake2.threads = self.fake.threads
        fake2.start()
        self.addCleanup(fake2.stop)
        self.assertEqual(self.reply().text, "while you were away")


class Steer(Base):
    def test_now_steers_running_turn(self):
        tid = self.follow()
        running = self.fake.start_turn(tid, "the person's prompt")
        m = self.send(tid, "urgent", now=True)
        st = self.fake.wait_call("turn/steer")[0]["params"]
        self.assertEqual(st["expectedTurnId"], running)
        self.assertEqual(st["clientUserMessageId"], "mailbox-message-" + m.id)
        self.assertEqual(st["input"][0]["text"], frames.frame_message("alice", "urgent"))
        self.assertTrue(wait_for(lambda: self.store.get(m.id).state == "taken"))
        self.assertEqual(self.turn_starts(), [])
        self.fake.agent_message(tid, "both handled")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, frames.MERGED_NOTICE)

    def test_now_overtakes_a_message_waiting_for_a_foreign_turn(self):
        tid = self.follow()
        running = self.fake.start_turn(tid, "the person's prompt")
        m1 = self.send(tid, "first")
        self.assertTrue(wait_for(lambda: self.store.get(m1.id).state == "at-session"))
        n = self.send(tid, "urgent", now=True)
        st = self.fake.wait_call("turn/steer")[0]["params"]
        self.assertEqual((st["expectedTurnId"], st["clientUserMessageId"]), (running, "mailbox-message-" + n.id))
        self.assertTrue(wait_for(lambda: self.store.get(n.id).state == "taken"))
        self.assertEqual(self.store.get(m1.id).state, "at-session")
        self.answer_with(("first done", "final_answer"))
        self.fake.agent_message(tid, "both")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, frames.MERGED_NOTICE)
        self.assertEqual(self.reply().text, "first done")
        self.assertEqual([c["params"]["clientUserMessageId"] for c in self.turn_starts()], ["mailbox-message-" + m1.id])

    def test_now_waits_for_our_own_turn_then_goes_next(self):
        tid = self.follow()
        self.fake.on_turn_start = None
        m1 = self.send(tid, "first")
        self.assertTrue(wait_for(lambda: self.store.get(m1.id).state == "taken"))
        m2 = self.send(tid, "second")
        n = self.send(tid, "urgent", now=True)
        time.sleep(0.3)
        self.assertEqual(self.fake.calls("turn/steer"), [])
        self.assertEqual(self.store.get(n.id).state, "queued")
        self.fake.agent_message(tid, "one")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "one")
        self.assertTrue(wait_for(lambda: len(self.turn_starts()) == 2))
        self.assertTrue(wait_for(lambda: self.store.get(n.id).state == "taken"))
        self.answer_with(("two", "final_answer"))
        self.fake.agent_message(tid, "urgent done")
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "urgent done")
        self.assertEqual(self.reply().text, "two")
        ids = [c["params"]["clientUserMessageId"] for c in self.turn_starts()]
        self.assertEqual(ids, ["mailbox-message-" + x for x in (m1.id, n.id, m2.id)])

    def test_now_on_unsubscribed_busy_thread_learns_turn_id(self):
        tid = self.follow()
        self.ad.free_after = 0.1
        self.fake.wait_call("thread/unsubscribe", timeout=3)
        self.ad.free_after = 60.0
        running = self.fake.start_turn(tid)
        self.assertTrue(wait_for(lambda: self.reg.get(tid).activity == "running"))
        self.send(tid, "urgent", now=True)
        st = self.fake.wait_call("turn/steer")[0]["params"]
        self.assertEqual(st["expectedTurnId"], running)

    def test_now_on_idle_thread_is_a_normal_delivery(self):
        tid = self.follow()
        self.answer_with(("normal", "final_answer"))
        self.send(tid, now=True)
        self.assertEqual(self.reply().text, "normal")
        self.assertEqual(self.fake.calls("turn/steer"), [])

    def test_steer_refused_falls_back_to_normal_delivery(self):
        tid = self.follow()
        self.fake.start_turn(tid)
        self.fake.fail_next("turn/steer", "no active turn to steer", code=-32600)
        m = self.send(tid, now=True)
        self.fake.wait_call("turn/steer")
        time.sleep(0.1)
        self.assertEqual(self.store.get(m.id).state, "at-session")
        self.answer_with(("later", "final_answer"))
        self.fake.complete_turn(tid)
        self.assertEqual(self.reply().text, "later")


class ServerWiring(unittest.TestCase):
    def setUp(self):
        self.dir = helpers.tmpdir(self)
        self.dir.mkdir(parents=True)
        self.sock = str(self.dir / "codex.sock")
        self.fake = FakeCodex(self.sock).start()
        self.addCleanup(self.fake.stop)

    def test_server_runs_the_adapter(self):
        tid = self.fake.create_thread(cwd="/w/cdx")
        srv = server.Server(self.dir, log=True, codex_socket=self.sock, codex_opts=FAST)
        srv.start()
        self.addCleanup(srv.stop)
        self.assertTrue(wait_for(lambda: srv.registry.get(tid)))
        self.fake.on_turn_start = None
        r = client.call("POST", "/send", {"to": "cdx", "text": "from the cli"}, state_dir=self.dir)
        st = self.fake.wait_call("turn/start")[0]["params"]
        self.assertEqual(st["clientUserMessageId"], "mailbox-message-" + r["message_id"])
        self.assertTrue(wait_for(lambda: srv.store.get(r["message_id"]).state == "taken"))
        self.fake.complete_turn(tid)
        # --now on a busy thread steers
        running = self.fake.start_turn(tid)
        self.assertTrue(wait_for(lambda: srv.registry.get(tid).activity == "running"))
        client.call("POST", "/send", {"to": "cdx", "text": "now", "now": True}, state_dir=self.dir)
        self.assertEqual(self.fake.wait_call("turn/steer")[0]["params"]["expectedTurnId"], running)
        with self.assertRaises(client.ClientError):
            client.call("POST", "/send", {"to": "cdx", "text": "x", "now": "yes"}, state_dir=self.dir)
        srv.stop()
        self.assertTrue(wait_for(lambda: self.fake.conns == []))

    def test_codex_session_ends_through_server(self):
        tid = self.fake.create_thread(cwd="/w/cdx")
        srv = server.Server(self.dir, log=True, codex_socket=self.sock, codex_opts=FAST)
        srv.start()
        self.addCleanup(srv.stop)
        self.assertTrue(wait_for(lambda: srv.registry.get(tid)))
        self.fake.close_thread(tid)
        self.assertTrue(wait_for(lambda: srv.registry.get(tid).ended))

    def test_server_restart_keeps_the_codex_answer(self):
        tid = self.fake.create_thread(cwd="/w/cdx")
        srv = server.Server(self.dir, log=True, codex_socket=self.sock, codex_opts=FAST)
        srv.start()
        self.addCleanup(srv.stop)
        self.assertTrue(wait_for(lambda: srv.registry.get(tid)))
        srv.registry.register(C1, "claude-code", "/w/alice")
        self.fake.on_turn_start = None
        m, _ = srv.store.send(Party(C1, "alice", "claude-code"), tid, "long review", "message")
        self.assertTrue(wait_for(lambda: srv.store.get(m.id).state == "taken"))
        srv.stop()  # as for a re-exec: the turn keeps running in codex
        srv2 = server.Server(self.dir, log=True, codex_socket=self.sock, codex_opts=FAST)
        srv2.start()
        self.addCleanup(srv2.stop)
        self.assertTrue(wait_for(lambda: srv2.registry.get(tid)))
        self.fake.agent_message(tid, "review done")
        self.fake.complete_turn(tid)
        # alice has not registered again yet: the reply waits in her queue
        r = srv2.store.next(C1, 5)
        self.assertEqual((r.kind, r.text, r.sender.id), ("reply", "review done", tid))
        self.assertEqual(len(self.fake.calls("turn/start")), 1)

    def test_tests_never_reach_the_real_daemon(self):
        self.assertTrue(os.environ.get("CODEX_CONTROL_SOCKET", "").startswith("/nonexistent"))


if __name__ == "__main__":
    unittest.main()
