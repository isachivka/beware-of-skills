import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from localmail import agterm, client
from localmail.agterm import Pane
from localmail.registry import Session

from .helpers import wait_for
from .test_server import A, B, InProcess

C = "cccccccc-0000-4000-8000-000000000003"
D = "dddddddd-0000-4000-8000-000000000004"


def sess(sid, pane=None, harness="claude-code", nested=False, title=None):
    return Session(sid, harness, "/w", sid, sid[:5], pane=pane, nested=nested, title=title)


def tab(name, named=True, tab_id="T1", right=False, argv=()):
    out = [Pane(tab_id + "-l", tab_id, "left", name, named, list(argv))]
    return out + [Pane(tab_id + "-r", tab_id, "right", name, named)] if right else out


class PlanTest(unittest.TestCase):
    def test_every_agent_in_a_tab_gets_a_name(self):
        got = agterm.plan(
            tab("Metrics check", right=True),
            [
                sess("in-codex", "T1-l", "codex-hooked", nested=True),
                sess("in-claude", "T1-l", nested=True),
                sess("main", "T1-l"),
                sess("codex", "T1-r", "codex-hooked"),
                sess("claude", "T1-r"),
            ],
        )
        self.assertEqual(
            got,
            {
                "main": "metrics-check",
                "in-codex": "metrics-check-codex-left",
                "in-claude": "metrics-check-claude-left",
                "codex": "metrics-check-codex-right",
                "claude": "metrics-check-claude-right",
            },
        )

    def test_status_emoji_and_symbols_are_dropped(self):
        got = agterm.plan(tab("🟢 👨‍🔬 jsfiller#14065 feat(fonts): [PDF-16708] numeric font we"), [sess("s", "T1-l")])
        self.assertEqual(got, {"s": "jsfiller-14065-feat-fonts-pdf"})

    def test_unnamed_tab_leaves_the_first_to_its_title(self):
        got = agterm.plan(
            tab("✳ Claude Code", named=False, right=True),
            [sess("main", "T1-l", title="Fix the login"), sess("x", "T1-r", "codex")],
        )
        self.assertEqual(got, {"main": None, "x": "fix-the-login-codex-right"})

    def test_emoji_only_tab_names_nobody(self):
        self.assertEqual(
            agterm.plan(tab("🟢", right=True), [sess("m", "T1-l"), sess("x", "T1-r")]), {"m": None}
        )

    def test_session_found_by_the_id_its_pane_resumes(self):
        for argv in (["claude", "--resume", "s"], ["claude", "--resume=s"], ["codex", "-c", "a=b", "resume", "s"]):
            self.assertEqual(agterm.plan(tab("esp", argv=argv), [sess("s")]), {"s": "esp"}, argv)
        fork = ["claude", "--resume", "s", "--fork-session"]
        self.assertEqual(agterm.plan(tab("esp", argv=fork), [sess("s")]), {})

    def test_unknown_pane_is_left_out(self):
        self.assertEqual(agterm.plan(tab("esp"), [sess("s", "gone"), sess("t")]), {})


class NestedTest(unittest.TestCase):
    TABLE = {
        10: (1, "/sbin/zmx"),
        20: (10, "/Users/me/.local/bin/claude"),
        30: (20, "/bin/zsh"),
        40: (30, "codex"),
    }

    def test_nested(self):
        self.assertFalse(agterm.is_nested(20, self.TABLE))
        self.assertTrue(agterm.is_nested(40, self.TABLE))

    def test_unknown_pid_and_loops(self):
        self.assertFalse(agterm.is_nested(99, self.TABLE))
        self.assertFalse(agterm.is_nested(5, {5: (6, "sh"), 6: (5, "sh")}))

    def test_ps_table_has_this_process(self):
        self.assertEqual(agterm.ps_table()[os.getpid()][0], os.getppid())


class ReadTest(unittest.TestCase):
    def ctl(self, script):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = Path(d.name) / "agtermctl"
        p.write_text("#!/bin/sh\n" + script)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return str(p)

    def test_reads_every_open_window(self):
        ctl = self.ctl(
            """case "$1 $3" in
"window --json") echo '{"ok":true,"result":{"windows":[{"id":"W1","open":true},{"id":"W2","open":true},{"id":"W3","open":false}]}}';;
"tree W1") echo '{"ok":true,"result":{"tree":{"workspaces":[{"sessions":[{"id":"T1","name":"One","title":"x","foreground":["claude"],"surfaces":[{"paneID":"P1","kind":"left"},{"paneID":"P2","kind":"right"}]}]}]}}}';;
"tree W2") echo '{"ok":true,"result":{"tree":{"workspaces":[{"sessions":[{"id":"T2","name":"y","title":"y","surfaces":[{"paneID":"P3","kind":"left"}]}]}]}}}';;
*) exit 9;;
esac"""
        )
        self.assertEqual(
            agterm.read(ctl),
            [
                Pane("P1", "T1", "left", "One", True, ["claude"]),
                Pane("P2", "T1", "right", "One", True, []),
                Pane("P3", "T2", "left", "y", False, []),
            ],
        )

    def test_failures_are_agterm_errors(self):
        for script in ("exit 1", "echo nope", "echo '{\"ok\":false}'"):
            with self.assertRaises(agterm.AgtermError):
                agterm.read(self.ctl(script))
        with self.assertRaises(agterm.AgtermError):
            agterm.read("/nonexistent/agtermctl")

    def test_switched_off(self):
        self.assertIsNone(agterm.find_ctl())


class ServerTabsTest(InProcess):
    def setUp(self):
        self.panes = tab("Weekly manager", right=True)
        super().setUp()

    def start(self, **kw):
        kw.setdefault("tabs", lambda: self.panes)
        kw.setdefault("tabs_interval", 0.05)
        return super().start(**kw)

    def name(self, sid):
        return self.srv.registry.name_of(sid)

    def named(self, sid, want):
        wait_for(lambda: self.name(sid) == want, 3)
        self.assertEqual(self.name(sid), want)

    def test_name_comes_and_follows_a_tab_rename(self):
        self.register(A, "/w/alpha", title="Задачи", pane_id="T1-l", pid=os.getpid())
        self.named(A, "weekly-manager")
        self.panes = tab("Hush")
        self.named(A, "hush")
        r = self.srv.registry
        self.assertEqual([r.resolve(n).id for n in ("hush", "weekly-manager", "задачи")], [A] * 3)

    def test_two_tabs_with_one_name(self):
        self.panes = tab("esp") + tab("esp", tab_id="T2")
        self.register(A, "/w/alpha", pane_id="T1-l")
        self.named(A, "esp")
        self.register(B, "/w/beta", pane_id="T2-l")
        self.named(B, "esp-2")
        self.srv.sync_tabs()
        self.assertEqual((self.name(A), self.name(B)), ("esp", "esp-2"))

    def test_after_clear_the_new_session_takes_the_name(self):
        self.register(A, "/w/alpha", pane_id="T1-l")
        self.named(A, "weekly-manager")
        self.m("/m/end", {"session_id": A, "load_id": "L1"})
        self.register(B, "/w/alpha", pane_id="T1-l")
        self.named(B, "weekly-manager")
        self.assertEqual(self.srv.registry.resolve("weekly-manager").id, B)

    def test_codex_hook_brings_its_pane(self):
        body = {"event": "SessionStart", "thread_id": D, "cwd": "/w/d", "pid": os.getpid(), "pane_id": "T1-r"}
        client.call("POST", "/hook/codex", body, state_dir=self.dir)
        self.named(D, "weekly-manager-codex-right")

    def test_agterm_down_keeps_names(self):
        self.register(A, "/w/alpha", pane_id="T1-l")
        self.named(A, "weekly-manager")

        def down():
            raise agterm.AgtermError("no socket")

        self.srv._read_tabs = down
        self.srv.sync_tabs()
        self.assertEqual(self.name(A), "weekly-manager")

    def test_name_survives_a_server_restart(self):
        self.register(A, "/w/alpha", title="Alpha", pane_id="T1-l")
        self.named(A, "weekly-manager")
        self.srv.stop()
        self.panes = []
        self.srv = self.start()
        self.assertEqual(self.register(A, "/w/alpha", title="Alpha", pane_id="T1-l")["name"], "weekly-manager")

    def test_resumed_outside_agterm_goes_back_to_its_title(self):
        self.register(A, "/w/alpha", title="Alpha", pane_id="T1-l")
        self.named(A, "weekly-manager")
        self.register(A, "/w/alpha", title="Alpha", load="L2", pane_id=None)
        self.assertEqual(self.name(A), "alpha")

    def test_older_module_without_pane_keeps_its_name(self):
        self.register(C, "/w/gamma")
        self.srv.sync_tabs()
        self.assertEqual(self.name(C), "gamma")

    def test_hand_set_name_reaches_it_under_the_tab_name(self):
        self.register(A, "/w/alpha", pane_id="T1-l")
        self.named(A, "weekly-manager")
        st, r = self.m("/m/name", {"session_id": A, "name": "peer-1-claude"})
        self.assertEqual((st, r), (200, {"name": "weekly-manager", "also": "peer-1-claude"}))
        self.assertEqual(self.srv.registry.resolve("peer-1-claude").id, A)

    def test_bad_pid_refused(self):
        st, _ = self.m("/m/register", {"session_id": A, "cwd": "/w", "load_id": "L1", "protocol": 1, "pid": "x"})
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
