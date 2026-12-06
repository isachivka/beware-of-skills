import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from localmail import cli, selftest


class RecordsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_claude_prompts_reads_plugin_prompts_only(self):
        d = self.tmp / "claude" / "projects" / "-w"
        d.mkdir(parents=True)
        rows = [
            {"type": "user", "message": {"content": "typed by the person"}},
            {"type": "user", "pluginPrompt": {"name": "bos", "text": "Reply from b via mailbox:\n\nX1"},
             "message": {"content": "The bos plugin sent a message:\nReply from b via mailbox:\n\nX1"}},
            {"type": "assistant", "message": {"content": "hi"}},
        ]
        (d / "S1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}):
            self.assertEqual(selftest.claude_prompts("S1"), ["Reply from b via mailbox:\n\nX1"])
            self.assertEqual(selftest.claude_turn_inputs("S1"),
                             ["The bos plugin sent a message:\nReply from b via mailbox:\n\nX1"])
            self.assertEqual(selftest.claude_prompts("S2"), [])

    def test_claude_tool_inputs(self):
        d = self.tmp / "claude" / "projects" / "-w"
        d.mkdir(parents=True)
        rows = [
            {"type": "user", "message": {"content": "call mcp__lararium__send with LAR1"}},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "name": "mcp__lararium__send", "input": {"to": "b", "text": "LAR1"}}]}},
        ]
        (d / "S3.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}):
            self.assertEqual(selftest.claude_tool_inputs("S3", "mcp__lararium__send"), [{"to": "b", "text": "LAR1"}])
            self.assertEqual(selftest.claude_tool_inputs("S3", "other"), [])

    def test_codex_user_texts_reads_user_messages(self):
        d = self.tmp / "codex" / "sessions" / "2026" / "12" / "06"
        d.mkdir(parents=True)
        rows = [
            {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                  "content": [{"type": "input_text", "text": "sys"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "Message from a"}]}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]
        (d / "rollout-2026-12-06T16-00-00-T1.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.tmp / "codex")}):
            self.assertEqual(selftest.codex_user_texts("T1"), ["Message from a"])


class AbortTests(unittest.TestCase):
    """An interrupted run still closes what it started, stops the dev server and writes the report."""

    def run_with(self, scenarios):
        tmp = tempfile.mkdtemp()
        closed, stopped = [], []
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGTERM_ENABLED": "1", "TMPDIR": tmp}), \
                mock.patch.object(selftest, "SCENARIOS", scenarios), \
                mock.patch.object(tempfile, "tempdir", tmp), \
                mock.patch.object(selftest.Run, "server_start", lambda self: None), \
                mock.patch.object(selftest.Run, "server_stop", lambda self: stopped.append(1)), \
                mock.patch.object(selftest.Agterm, "close_all", lambda self: closed.append(1)):
            code = selftest.run_live(True, False, None, out)
        reports = list(Path(tmp).glob("mbst-*/state/selftest/*.md"))
        return code, out.getvalue(), reports, closed, stopped

    def test_ctrl_c(self):
        def boom(r, b, ev):
            raise KeyboardInterrupt

        code, out, reports, closed, stopped = self.run_with(
            [("one", lambda r, b, ev: "fine"), ("two", boom), ("three", lambda r, b, ev: "never")])
        self.assertEqual(code, 130)
        self.assertEqual((closed, stopped), ([1], [1]))
        self.assertEqual(len(reports), 1)
        text = reports[0].read_text()
        self.assertIn("Interrupted", text)
        self.assertIn("| one | PASS", text)
        self.assertNotIn("| three |", text)

    def test_sigterm(self):
        import signal

        def term(r, b, ev):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            return "not reached"

        code, out, reports, closed, stopped = self.run_with([("t", term)])
        self.assertEqual(code, 130)
        self.assertEqual((closed, stopped), ([1], [1]))
        self.assertIn("Aborted by signal", reports[0].read_text())


class QueueTests(unittest.TestCase):
    def test_queued_reads_the_persisted_queue(self):
        r = selftest.Run.__new__(selftest.Run)
        r.sd = Path(tempfile.mkdtemp())
        (r.sd / "sessions").mkdir()
        (r.sd / "sessions" / "S.json").write_text(json.dumps(
            {"owed": {}, "queue": [{"id": "m1", "state": "at-session"}, {"id": "m2", "state": "queued"}]}))
        self.assertEqual(r.queued("S"), {"m1": "at-session", "m2": "queued"})
        self.assertEqual(r.queued("none"), {})

    def test_exactly_once(self):
        r = selftest.Run.__new__(selftest.Run)
        ev = []
        with mock.patch.object(selftest, "SETTLE", 0.0):
            r.exactly_once("x", lambda: 1, ev, selftest.Budget(5))
            with self.assertRaises(selftest.Failed):
                r.exactly_once("x", lambda: 2, ev, selftest.Budget(5))


class CliTests(unittest.TestCase):
    def test_live_outside_agterm_refuses(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGTERM_ENABLED": ""}):
            self.assertEqual(cli.main(["selftest", "--live", "--dev"], out=out), 2)
        self.assertIn("inside agterm", out.getvalue())

    def test_unknown_scenario_refused(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGTERM_ENABLED": "1"}):
            self.assertEqual(cli.main(["selftest", "--live", "--dev", "--only", "nope"], out=out), 2)
        self.assertIn("unknown scenario", out.getvalue())

    def test_scenario_names_unique(self):
        names = [n for n, _ in selftest.SCENARIOS]
        self.assertEqual(len(names), len(set(names)))

    def test_bumped_version(self):
        self.assertEqual(selftest._bumped("0.1.0"), "0.1.1")
        self.assertEqual(selftest._bumped("1.2"), "1.2.1")


UPDATE_OFFER = """  >_ OpenAI Codex (v0.166.0)
  Update available · 0.166.0 → 0.174.0
› 1. Update now (runs `npm install -g @openai/codex`)
  2. Skip
  3. Skip until next version
"""


class FakeAgterm(object):
    def __init__(self, screens):
        self.screens = list(screens)
        self.typed = []

    def text(self, sid, pane=None, all_=True):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

    def type(self, sid, text, pane=None):
        self.typed.append(text)


class WaitCodexPromptTests(unittest.TestCase):
    def wait(self, screens):
        run = mock.Mock()
        run.ag = FakeAgterm(screens)
        p = selftest.Pane("x", "codex", "sid", "/tmp")
        selftest.Run.wait_codex_prompt(run, p, selftest.Budget(30), settle=3, every=0.0)
        return run.ag

    def test_a_dialog_after_the_prompt_is_closed_before_typing(self):
        ag = self.wait([CODEX_READY, UPDATE_OFFER, CODEX_READY, CODEX_READY, CODEX_READY])
        self.assertEqual(ag.typed, ["\x1b"])
        self.assertEqual(ag.screens, [CODEX_READY])  # it waited for three quiet polls after the dialog

    def test_hooks_review_then_prompt(self):
        self.assertEqual(self.wait([HOOKS_REVIEW, CODEX_READY]).typed, ["\x1b"])


if __name__ == "__main__":
    unittest.main()


HOOKS_REVIEW = """  >_ OpenAI Codex (v0.166.0)
  Hooks
  Lifecycle hooks from config and enabled plugins.
  ⚠ 13 hooks need review before they can run.
  Event                 Installed   Active      Review      Description
› PreToolUse            2           1           1           Before a tool executes
  SessionStart          3           1           2           When a new session starts
↓
  t trust all · enter review · esc close
"""

CODEX_READY = """  >_ OpenAI Codex (v0.172.0)
  /review - review any changes and find issues
› Ask Codex to do anything
  GPT-6-Astra medium · /tmp
"""


class CodexScreenTests(unittest.TestCase):
    def test_hooks_review_is_closed_not_ready(self):
        # the list cursor "›" must not pass for the prompt: typing there would hit "t" (trust all)
        self.assertEqual(selftest.codex_screen_key(HOOKS_REVIEW), "\x1b")

    def test_update_prompt_is_skipped(self):
        screen = "  Update available · 0.172.0 → 0.174.0\n› 1. Update now\n  2. Skip\n  3. Skip until next version\n"
        self.assertEqual(selftest.codex_screen_key(screen), "\x1b")

    def test_directory_trust_is_accepted(self):
        self.assertEqual(selftest.codex_screen_key("Do you trust the contents of this directory?\n› 1. Yes"), "\r")

    def test_prompt_is_ready(self):
        self.assertIsNone(selftest.codex_screen_key(CODEX_READY))
        self.assertTrue(selftest.codex_screen_ready(CODEX_READY))
        self.assertFalse(selftest.codex_screen_ready(HOOKS_REVIEW))
