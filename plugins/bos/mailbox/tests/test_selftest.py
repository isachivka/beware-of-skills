import io
import json
import os
import tempfile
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


if __name__ == "__main__":
    unittest.main()
