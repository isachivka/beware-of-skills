import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from localmail import frames
from localmail.messages import Message, MessageStore, Party, SendError
from localmail.registry import Registry


class MessagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.reg = Registry(self.dir, git_branch=lambda c: None, pid_alive=lambda p: False)
        self.refuse = {}
        self.store = self.make()
        self.a = self.reg.register("aaaaaaaa-1", "claude-code", "/w/alpha")
        self.b = self.reg.register("bbbbbbbb-2", "codex", "/w/beta")
        self.pa = Party(self.a.id, self.a.name, "claude-code")
        self.pb = Party(self.b.id, self.b.name, "codex")
        self.cli = Party(None, "mailbox", "cli")

    def make(self):
        return MessageStore(self.reg, self.dir, can_receive=lambda s: self.refuse.get(s.id))

    def test_frames_copy(self):
        self.assertEqual(
            frames.frame_reply("bob", "hi"),
            "Reply from bob via mailbox:\n\nhi\n\n(This is a reply. Do not answer it.)",
        )
        self.assertTrue(frames.frame_message("bob", "hi").startswith("Message from bob via mailbox:\n\nhi\n\n"))
        self.assertIn("go back to bob as your reply by themselves", frames.frame_message("bob", "hi"))

    def test_send_and_next(self):
        m, note = self.store.send(self.pa, self.b.name, "hello", "message")
        self.assertIsNone(note)
        self.assertEqual((m.to_id, m.kind, m.state, m.sender.name), (self.b.id, "message", "queued", self.a.name))
        got = self.store.next(self.b.id, 0)
        self.assertEqual(got.id, m.id)
        self.assertEqual(got.state, "at-session")
        self.assertIsNone(self.store.next(self.b.id, 0))

    def test_fifo_and_requeue_front(self):
        m1, _ = self.store.send(self.pa, self.b.name, "1", "message")
        m2, _ = self.store.send(self.pa, self.b.name, "2", "message")
        g1 = self.store.next(self.b.id, 0)
        self.assertEqual(g1.id, m1.id)
        self.store.requeue_front(g1)
        self.assertEqual(g1.state, "queued")
        self.assertEqual(self.store.next(self.b.id, 0).id, m1.id)
        self.store.report(self.b.id, m1.id, "taken")
        self.assertEqual(self.store.next(self.b.id, 0).id, m2.id)

    def test_next_blocks_until_send(self):
        out = []
        t = threading.Thread(target=lambda: out.append(self.store.next(self.b.id, 5)))
        t.start()
        time.sleep(0.1)
        m, _ = self.store.send(self.pa, self.b.name, "x", "message")
        t.join(3)
        self.assertEqual(out[0].id, m.id)

    def test_next_times_out(self):
        t0 = time.time()
        self.assertIsNone(self.store.next(self.b.id, 0.2))
        self.assertGreaterEqual(time.time() - t0, 0.15)

    def test_reply_rule(self):
        self.store.send(self.pa, self.b.name, "q", "message")
        r, _ = self.store.send(self.pb, self.a.name, "ans", "reply")
        self.assertEqual(r.kind, "reply")
        with self.assertRaises(SendError):  # second reply
            self.store.send(self.pb, self.a.name, "again", "reply")
        with self.assertRaises(SendError):  # reply to a reply
            self.store.send(self.pa, self.b.name, "re-reply", "reply")

    def test_unprompted_reply_and_cli_reply(self):
        with self.assertRaises(SendError):
            self.store.send(self.pb, self.a.name, "x", "reply")
        self.store.send(self.cli, self.b.name, "q", "message")
        with self.assertRaises(SendError):
            self.store.send(self.pb, "mailbox", "ans", "reply")
        with self.assertRaises(SendError):
            self.store.send(self.cli, self.b.name, "ans", "reply")

    def test_owed_counts(self):
        self.store.send(self.pa, self.b.name, "q1", "message")
        self.store.send(self.pa, self.b.name, "q2", "message")
        self.store.send(self.pb, self.a.name, "r1", "reply")
        self.store.send(self.pb, self.a.name, "r2", "reply")
        with self.assertRaises(SendError):
            self.store.send(self.pb, self.a.name, "r3", "reply")

    def test_self_send_empty(self):
        with self.assertRaises(SendError):
            self.store.send(self.pa, self.a.name, "me", "message")
        for t in ("", "   \n"):
            with self.assertRaises(SendError):
                self.store.send(self.pa, self.b.name, t, "message")

    def test_unknown_ambiguous_offline(self):
        with self.assertRaises(SendError) as c:
            self.store.send(self.pa, "nobody", "x", "message")
        self.assertIn(self.b.name, str(c.exception))
        self.reg.end(self.b.id)
        with self.assertRaises(SendError) as c:
            self.store.send(self.pa, self.b.name, "x", "message")
        self.assertIn("offline", str(c.exception))
        self.assertIn(self.a.name, str(c.exception))
        self.assertIsNone(self.store.next(self.b.id, 0))

    def test_ambiguous(self):
        self.reg.register("bbbbbbbb-3", "codex", "/w/gamma")
        with self.assertRaises(SendError) as c:
            self.store.send(self.pa, "bbbbbbbb", "x", "message")
        self.assertIn("ambiguous", str(c.exception))

    def test_hooked_refused(self):
        h = self.reg.register("hhhhhhhh-4", "codex-hooked", "/w/hook", pid=1)
        with self.assertRaises(SendError) as c:
            self.store.send(self.pa, h.name, "x", "message")
        self.assertEqual(str(c.exception), frames.HOOKED_REFUSAL.format(name=h.name))

    def test_can_receive_hook(self):
        self.refuse[self.b.id] = "restarting; send again in a moment"
        with self.assertRaises(SendError) as c:
            self.store.send(self.pa, self.b.name, "x", "message")
        self.assertIn("send again in a moment", str(c.exception))
        self.assertIsNone(self.store.next(self.b.id, 0))

    def test_notes(self):
        self.reg.set_activity(self.b.id, "running")
        _, note = self.store.send(self.pa, self.b.name, "x", "message")
        self.assertEqual(note, frames.BUSY_NOTE.format(name=self.b.name))
        self.reg.set_activity(self.b.id, "waiting")
        _, note = self.store.send(self.pa, self.b.name, "x", "message")
        self.assertEqual(note, frames.WAITING_NOTE.format(name=self.b.name))

    def test_report_idempotent_and_refused(self):
        m, _ = self.store.send(self.pa, self.b.name, "x", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m.id, "taken")
        self.store.report(self.b.id, m.id, "taken")
        self.assertEqual(m.state, "taken")
        m2, _ = self.store.send(self.pa, self.b.name, "y", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m2.id, "refused", "no stream")
        self.assertEqual((m2.state, m2.reason), ("refused", "no stream"))
        self.assertIsNone(self.store.next(self.b.id, 0))

    def test_report_held_keeps(self):
        m, _ = self.store.send(self.pa, self.b.name, "x", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m.id, "held")
        self.assertEqual(m.state, "at-session")
        self.assertTrue((self.dir / "sessions" / (self.b.id + ".json")).exists())

    def test_drop_for(self):
        m1, _ = self.store.send(self.pa, self.b.name, "1", "message")
        m2, _ = self.store.send(self.pa, self.b.name, "2", "message")
        self.store.next(self.b.id, 0)
        self.store.drop_for(self.b.id, "session ended")
        for m in (m1, m2):
            self.assertEqual((m.state, m.reason), ("removed", "session ended"))
        self.assertFalse((self.dir / "sessions" / (self.b.id + ".json")).exists())
        self.assertIsNone(self.store.next(self.b.id, 0))

    def test_persist_and_reload(self):
        m1, _ = self.store.send(self.pa, self.b.name, "1", "message")
        m2, _ = self.store.send(self.pa, self.b.name, "2", "message")
        self.store.next(self.b.id, 0)  # m1 at-session
        path = self.dir / "sessions" / (self.b.id + ".json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        json.loads(path.read_text())
        s2 = self.make()
        s2.load()
        g = s2.next(self.b.id, 0)
        self.assertEqual(g.id, m1.id)
        self.assertEqual((g.text, g.sender.name, g.sender.id), ("1", self.a.name, self.a.id))
        s2.report(self.b.id, g.id, "taken")
        s2.report(self.b.id, g.id, "taken")
        self.assertEqual(s2.next(self.b.id, 0).id, m2.id)
        self.assertIsNone(s2.next(self.b.id, 0))

    def test_owed_survives_reload(self):
        self.store.send(self.pa, self.b.name, "q", "message")
        s2 = self.make()
        s2.load()
        s2.send(self.pb, self.a.name, "ans", "reply")



class NoticeTest(MessagesTest):
    """I1: a queued message that ends refused or removed is reported to its sender."""

    def setUp(self):
        super().setUp()
        self.logged = []

    def make(self):
        return MessageStore(
            self.reg, self.dir, can_receive=lambda s: self.refuse.get(s.id), log=lambda *a: self.logged.append(a)
        )

    def queued(self, sid):
        return [m for m in self.store._queues.get(sid, [])]

    def test_refused_message_notifies_sender(self):
        m, _ = self.store.send(self.pa, self.b.name, "q", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m.id, "refused", "prompt refused by Claude Code")
        [n] = self.queued(self.a.id)
        self.assertEqual((n.kind, n.notice, n.sender.id, n.sender.name), ("reply", True, None, "mailbox"))
        self.assertEqual(n.text, "Not delivered to %s: prompt refused by Claude Code" % self.b.name)
        self.assertEqual(
            frames.frame_reply(n.sender.name, n.text),
            "Reply from mailbox via mailbox:\n\n%s\n\n(This is a reply. Do not answer it.)" % n.text,
        )
        # no owed credit used or created: alpha still cannot reply to beta, beta's credit was returned
        self.assertEqual(self.store._owed.get((self.b.id, self.a.id), 0), 0)
        self.assertEqual(self.store._owed.get((self.a.id, self.b.id), 0), 0)
        with self.assertRaises(SendError):
            self.store.send(self.pb, self.a.name, "late answer", "reply")

    def test_removed_messages_notify_sender_each(self):
        m1, _ = self.store.send(self.pa, self.b.name, "1", "message")
        m2, _ = self.store.send(self.pa, self.b.name, "2", "message")
        self.store.next(self.b.id, 0)
        self.store.drop_for(self.b.id, "session ended before delivery")
        texts = [n.text for n in self.queued(self.a.id)]
        self.assertEqual(texts, ["Not delivered to %s: session ended before delivery" % self.b.name] * 2)

    def test_no_notice_for_cli_sender_reply_or_taken(self):
        m, _ = self.store.send(self.cli, self.b.name, "from cli", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m.id, "refused", "x")
        q, _ = self.store.send(self.pb, self.a.name, "q", "message")  # beta owes nothing; alpha owes beta
        r, _ = self.store.send(self.pa, self.b.name, "answer", "reply")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, r.id, "refused", "x")
        t, _ = self.store.send(self.pa, self.b.name, "t", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, t.id, "taken")
        self.assertEqual([n for n in self.queued(self.a.id) if n.notice], [])
        self.assertEqual(self.queued(self.b.id), [])

    def test_failed_notice_is_only_logged(self):
        m, _ = self.store.send(self.pa, self.b.name, "q", "message")
        self.store.next(self.b.id, 0)
        self.store.report(self.b.id, m.id, "refused", "gone")
        [n] = self.queued(self.a.id)
        self.store.next(self.a.id, 0)
        self.store.report(self.a.id, n.id, "refused", "alpha reloaded")
        self.assertEqual(self.queued(self.a.id), [])
        self.assertEqual(self.queued(self.b.id), [])
        self.assertTrue(any("notice" in a[0] and "not delivered" in a[0] for a in self.logged))
        # a dropped notice is only logged too
        m2, _ = self.store.send(self.pa, self.b.name, "q2", "message")
        self.store.drop_for(self.b.id, "ended")
        self.store.drop_for(self.a.id, "ended")
        self.assertEqual(self.store._queues, {})

    def test_sender_gone_is_only_logged(self):
        m, _ = self.store.send(self.pa, self.b.name, "q", "message")
        self.reg.end(self.a.id)
        self.store.drop_for(self.b.id, "ended")
        self.assertEqual(self.queued(self.a.id), [])
        self.assertTrue(self.logged)

    def test_notice_survives_reload(self):
        m, _ = self.store.send(self.pa, self.b.name, "q", "message")
        self.store.drop_for(self.b.id, "ended")
        s2 = self.make()
        s2.load()
        n = s2.next(self.a.id, 0)
        self.assertEqual((n.notice, n.kind, n.sender.name), (True, "reply", "mailbox"))


if __name__ == "__main__":
    unittest.main()
