"""setup / autostart / doctor / wrapper / re-exec (Task 10). Temp homes only: nothing here touches the real ~."""
import io
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import helpers
from tests.helpers import tcp, wait_for

from localmail import VERSION, cli, client, hook, newer, setup, version_tuple

BOS = Path(helpers.PKG).parent  # plugins/bos
MAILBOX_BIN = BOS / "bin" / "mailbox"

LARARIUM_HOOKS = {
    "hooks": {
        "SessionStart": [{"hooks": [{"type": "command", "command": "sh /h/.lararium/hooks/codex.sh SessionStart", "timeout": 5}]}],
        "PreToolUse": [{"hooks": [{"type": "command", "command": "sh /h/.lararium/hooks/codex.sh PreToolUse", "timeout": 5}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "sh /h/.lararium/hooks/codex.sh Stop", "timeout": 5}]}],
        "SessionEnd": [{"hooks": [{"type": "command", "command": "sh /h/.lararium/hooks/codex.sh SessionEnd", "timeout": 3}]}],
    }
}

CONFIG = """model = "gpt-5.6-sol"

[mcp_servers.node_repl]
args = []
command = "/bin/node_repl"

[mcp_servers.node_repl.env]
A = "1"

# >>> someone's comment >>>
[[hooks.SessionStart]]
[[hooks.SessionStart.hooks]]
type = "command"
command = "x"

[otel]
exporter = "none"
"""


def temp_home(tc) -> Path:
    t = tempfile.TemporaryDirectory(prefix="mbh")
    tc.addCleanup(t.cleanup)
    return Path(os.path.realpath(t.name))


def fake_codex_list(calls=None, fail=None):
    """A `codex mcp list --json` stand-in: reads config.toml for our table only."""

    def run(codex_home):
        if calls is not None:
            calls.append(Path(codex_home))
        if fail is not None and fail(Path(codex_home)):
            return 1, "", "Error: failed to load configuration"
        text = (Path(codex_home) / "config.toml").read_text() if (Path(codex_home) / "config.toml").exists() else ""
        lines = text.splitlines()
        out = []
        if "[mcp_servers.mailbox]" in lines:
            i = lines.index("[mcp_servers.mailbox]")
            cmd = json.loads(lines[i + 1].split(" = ", 1)[1])
            args = json.loads(lines[i + 2].split(" = ", 1)[1])
            out.append({"name": "mailbox", "transport": {"type": "stdio", "command": cmd, "args": args}})
        return 0, json.dumps(out), ""

    return run


class VersionTests(unittest.TestCase):
    def test_version_comes_from_the_version_file(self):
        self.assertEqual(VERSION, (BOS / "mailbox" / "VERSION").read_text().strip())
        self.assertEqual(VERSION, "0.1.0")

    def test_semver_compare(self):
        self.assertEqual(version_tuple("1.2"), (1, 2, 0))
        self.assertEqual(version_tuple("bogus"), ())
        self.assertTrue(newer("0.2.0", "0.1.9"))
        self.assertTrue(newer("0.10.0", "0.9.0"))
        self.assertFalse(newer("0.1.0", "0.1.0"))
        self.assertFalse(newer("0.1.0-rc1", "0.1.0"))
        self.assertFalse(newer("x", "0.1.0"))
        self.assertFalse(newer(None, "0.1.0"))


class ConfigEditTests(unittest.TestCase):
    W = "/h/.local/bin/mailbox"

    def test_add_appends_our_table_and_keeps_the_rest(self):
        out = setup.edit_config(CONFIG, self.W, remove=False)
        self.assertTrue(out.startswith(CONFIG))
        self.assertIn(
            '[mcp_servers.mailbox]\ncommand = "/h/.local/bin/mailbox"\nargs = ["mcp"]\n'
            'default_tools_approval_mode = "approve"\n',
            out,
        )

    def test_rerun_replaces_in_place_and_is_idempotent(self):
        old = CONFIG.replace(
            "[mcp_servers.node_repl.env]",
            '[mcp_servers.mailbox]\ncommand = "/old/mailbox"\nargs = ["mcp"]\n\n'
            '[mcp_servers.mailbox.env]\nX = "1"\n\n[mcp_servers.node_repl.env]',
        )
        out = setup.edit_config(old, self.W, remove=False)
        self.assertNotIn("/old/mailbox", out)
        self.assertNotIn("[mcp_servers.mailbox.env]", out)
        self.assertLess(out.index("[mcp_servers.mailbox]"), out.index("[mcp_servers.node_repl.env]"))
        self.assertEqual(out.count("[mcp_servers.mailbox]"), 1)
        self.assertEqual(setup.edit_config(out, self.W, remove=False), out)
        self.assertEqual(setup.edit_config(out, self.W, remove=True), CONFIG)

    def test_remove_leaves_a_comment_before_the_next_table(self):
        text = CONFIG + '\n[mcp_servers.mailbox]\ncommand = "x"\n\n# keep me\n[tail]\na = 1\n'
        out = setup.edit_config(text, self.W, remove=True)
        self.assertNotIn("mailbox", out)
        self.assertIn("# keep me\n[tail]\na = 1\n", out)

    def test_quoted_header_is_ours_and_lookalikes_are_not(self):
        text = '[mcp_servers."mailbox"]\ncommand = "x"\n\n[mcp_servers.mailbox2]\ncommand = "y"\n'
        out = setup.edit_config(text, self.W, remove=True)
        self.assertEqual(out, '[mcp_servers.mailbox2]\ncommand = "y"\n')

    def test_remove_without_our_table_changes_nothing(self):
        self.assertEqual(setup.edit_config(CONFIG, self.W, remove=True), CONFIG)

    def test_empty_file(self):
        out = setup.edit_config("", self.W, remove=False)
        self.assertTrue(out.startswith("[mcp_servers.mailbox]\n"))
        self.assertEqual(setup.edit_config(out, self.W, remove=True), "")


class HooksEditTests(unittest.TestCase):
    W = "/h/.local/bin/mailbox"

    def test_add_appends_our_four_without_reordering(self):
        data = json.loads(json.dumps(LARARIUM_HOOKS))
        out = setup.edit_hooks(data, self.W, remove=False)
        self.assertEqual(list(out["hooks"]), ["SessionStart", "PreToolUse", "Stop", "SessionEnd", "UserPromptSubmit"])
        for ev in setup.HOOK_EVENTS:
            groups = out["hooks"][ev]
            cmd = groups[-1]["hooks"][0]["command"]
            self.assertEqual(cmd, "/h/.local/bin/mailbox hook codex " + ev)
            if ev in LARARIUM_HOOKS["hooks"]:
                self.assertEqual(groups[0], LARARIUM_HOOKS["hooks"][ev][0])  # index 0 kept (Codex trust keys)
                self.assertEqual(len(groups), 2)
        self.assertEqual(out["hooks"]["PreToolUse"], LARARIUM_HOOKS["hooks"]["PreToolUse"])

    def test_rerun_replaces_in_place_and_remove_only_ours(self):
        data = json.loads(json.dumps(LARARIUM_HOOKS))
        once = setup.edit_hooks(data, "/old home/.local/bin/mailbox", remove=False)
        self.assertEqual(once["hooks"]["Stop"][1]["hooks"][0]["command"], "'/old home/.local/bin/mailbox' hook codex Stop")
        once["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "later-tool"}]})
        twice = setup.edit_hooks(json.loads(json.dumps(once)), self.W, remove=False)
        stop = [g["hooks"][0]["command"] for g in twice["hooks"]["Stop"]]
        self.assertEqual(stop, ["sh /h/.lararium/hooks/codex.sh Stop", self.W + " hook codex Stop", "later-tool"])
        gone = setup.edit_hooks(twice, self.W, remove=True)
        self.assertEqual(gone["hooks"]["SessionStart"], LARARIUM_HOOKS["hooks"]["SessionStart"])
        self.assertNotIn("UserPromptSubmit", gone["hooks"])
        self.assertEqual([g["hooks"][0]["command"] for g in gone["hooks"]["Stop"]], stop[:1] + stop[2:])

    def test_empty(self):
        out = setup.edit_hooks({}, self.W, remove=False)
        self.assertEqual(list(out["hooks"]), list(setup.HOOK_EVENTS))
        self.assertEqual(out["hooks"]["Stop"][0]["hooks"][0]["timeout"], setup.HOOK_TIMEOUT)
        self.assertEqual(setup.edit_hooks(out, self.W, remove=True), {"hooks": {}})


class SetupCodexTests(unittest.TestCase):
    def setUp(self):
        self.home = temp_home(self)
        self.cx = self.home / ".codex"
        self.cx.mkdir()
        (self.cx / "config.toml").write_text(CONFIG)
        os.chmod(str(self.cx / "config.toml"), 0o640)
        (self.cx / "hooks.json").write_text(json.dumps(LARARIUM_HOOKS, indent=2) + "\n")
        os.chmod(str(self.cx / "hooks.json"), 0o600)
        self.wrapper = setup.wrapper_path(self.home)

    def mode(self, name):
        return stat.S_IMODE(os.stat(str(self.cx / name)).st_mode)

    def test_add_then_remove(self):
        calls = []
        msgs = setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list(calls))
        self.assertTrue(msgs)
        text = (self.cx / "config.toml").read_text()
        self.assertIn('command = "%s"' % self.wrapper, text)
        self.assertTrue(text.startswith(CONFIG))
        self.assertEqual(self.mode("config.toml"), 0o640)
        self.assertEqual(self.mode("hooks.json"), 0o600)
        hooks = json.loads((self.cx / "hooks.json").read_text())
        self.assertEqual(hooks["hooks"]["Stop"][1]["hooks"][0]["command"], "%s hook codex Stop" % self.wrapper)
        self.assertGreaterEqual(len(calls), 2)  # before (the file loads) and after (ours is there)
        self.assertTrue(all(c == self.cx for c in calls))
        setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list())
        self.assertEqual((self.cx / "config.toml").read_text(), text)
        setup.setup_codex(self.cx, remove=True, home=self.home, run=fake_codex_list())
        self.assertEqual((self.cx / "config.toml").read_text(), CONFIG)
        self.assertEqual(json.loads((self.cx / "hooks.json").read_text()), LARARIUM_HOOKS)
        self.assertEqual(self.mode("config.toml"), 0o640)

    def test_validation_failure_restores_both_files(self):
        before_cfg = (self.cx / "config.toml").read_bytes()
        before_hooks = (self.cx / "hooks.json").read_bytes()
        ours = lambda h: "[mcp_servers.mailbox]" in (h / "config.toml").read_text()  # noqa: E731
        with self.assertRaises(setup.SetupError) as e:
            setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list(fail=ours))
        self.assertIn("restored", str(e.exception))
        self.assertEqual((self.cx / "config.toml").read_bytes(), before_cfg)
        self.assertEqual((self.cx / "hooks.json").read_bytes(), before_hooks)
        self.assertEqual(self.mode("config.toml"), 0o640)

    def test_unloadable_config_is_refused_untouched(self):
        before = (self.cx / "config.toml").read_bytes()
        with self.assertRaises(setup.SetupError):
            setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list(fail=lambda h: True))
        self.assertEqual((self.cx / "config.toml").read_bytes(), before)

    def test_bad_hooks_json_is_refused(self):
        (self.cx / "hooks.json").write_text("{not json")
        with self.assertRaises(setup.SetupError):
            setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list())
        self.assertEqual((self.cx / "config.toml").read_text(), CONFIG)

    def test_fresh_codex_home(self):
        cx = self.home / "fresh"
        setup.setup_codex(cx, remove=False, home=self.home, run=fake_codex_list())
        self.assertEqual(stat.S_IMODE(os.stat(str(cx / "config.toml")).st_mode), 0o600)
        self.assertIn("[mcp_servers.mailbox]", (cx / "config.toml").read_text())
        self.assertEqual(len(json.loads((cx / "hooks.json").read_text())["hooks"]), 4)

    def test_symlinked_config_is_edited_through_the_link(self):
        real = self.home / "dotfiles-config.toml"
        shutil.move(str(self.cx / "config.toml"), str(real))
        os.symlink(str(real), str(self.cx / "config.toml"))
        setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list())
        self.assertTrue((self.cx / "config.toml").is_symlink())
        self.assertIn("[mcp_servers.mailbox]", real.read_text())

    def test_missing_codex_is_refused(self):
        def run(h):
            raise FileNotFoundError("codex")

        with self.assertRaises(setup.SetupError):
            setup.setup_codex(self.cx, remove=False, home=self.home, run=run)

    @unittest.skipUnless(shutil.which("codex"), "codex not installed")
    def test_real_codex_accepts_our_table(self):
        cx = self.home / "realcx"
        cx.mkdir()
        (cx / "config.toml").write_text('[mcp_servers.other]\ncommand = "/bin/echo"\n')
        setup.setup_codex(cx, remove=False, home=self.home)
        rc, out, err = setup.run_codex_list(cx)
        self.assertEqual(rc, 0, err)
        names = {s["name"]: s for s in json.loads(out)}
        self.assertEqual(names["mailbox"]["transport"]["command"], str(self.wrapper))
        self.assertEqual(names["mailbox"]["transport"]["args"], ["mcp"])
        setup.setup_codex(cx, remove=True, home=self.home)
        self.assertEqual((cx / "config.toml").read_text(), '[mcp_servers.other]\ncommand = "/bin/echo"\n')


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.home = temp_home(self)

    def fake_root(self, name, mtime=None) -> Path:
        r = self.home / ".claude/plugins/cache/beware-of-skills/bos" / name
        (r / "bin").mkdir(parents=True)
        (r / "bin" / "mailbox").write_text(
            "import os, sys\nprint(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\nprint(sys.argv[1:])\n"
        )
        if mtime is not None:
            os.utime(str(r), (mtime, mtime))
        return r

    def installed(self, path):
        f = self.home / ".claude/plugins/installed_plugins.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        entry = {"scope": "user", "installPath": str(path), "version": "abc", "lastUpdated": "2026-12-06T10:00:00Z"}
        f.write_text(json.dumps({"version": 2, "plugins": {"bos@beware-of-skills": [entry], "x@y": []}}))

    def run_wrapper(self, *args, env=None):
        w = setup.install_wrapper(self.home / ".local" / "bin")
        e = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        e.update(env or {})
        r = subprocess.run([str(w)] + list(args), env=e, capture_output=True, text=True, timeout=10)
        return r.returncode, r.stdout.splitlines(), r.stderr

    def test_installed_plugins_install_path_wins(self):
        a = self.fake_root("aaaa", mtime=1000)
        self.fake_root("bbbb", mtime=2000)
        self.installed(a)
        rc, out, err = self.run_wrapper("ls", "-l")
        self.assertEqual((rc, out), (0, [str(a), "['ls', '-l']"]), err)

    def test_newest_cache_dir_when_not_registered(self):
        self.fake_root("aaaa", mtime=1000)
        b = self.fake_root("bbbb", mtime=2000)
        self.installed(self.home / "gone")
        self.assertEqual(self.run_wrapper("x")[1][0], str(b))

    def test_checkout_fallback_and_root_override(self):
        co = self.home / "pets/beware-of-skills/plugins/bos"
        (co / "bin").mkdir(parents=True)
        shutil.copy(str(self.fake_root("t") / "bin" / "mailbox"), str(co / "bin" / "mailbox"))
        shutil.rmtree(str(self.home / ".claude"))
        self.assertEqual(self.run_wrapper("x")[1][0], str(co))
        other = self.fake_root("zzzz")
        self.assertEqual(self.run_wrapper("x", env={"MAILBOX_ROOT": str(other)})[1][0], str(other))

    def test_nothing_installed(self):
        rc, out, err = self.run_wrapper("ls")
        self.assertEqual(rc, 1)
        self.assertIn("bos", err)
        self.assertEqual(self.run_wrapper("hook", "codex", "Stop")[0], 0)  # a hook never blocks Codex

    def test_runs_the_real_mailbox(self):
        rc, out, err = self.run_wrapper("--version", env={"MAILBOX_ROOT": str(BOS)})
        self.assertEqual((rc, out), (0, ["mailbox " + VERSION]), err)

    def test_install_is_idempotent_and_executable_and_refuses_a_stranger(self):
        bd = self.home / ".local" / "bin"
        w = setup.install_wrapper(bd)
        self.assertEqual(w, setup.wrapper_path(self.home))
        self.assertTrue(os.access(str(w), os.X_OK))
        self.assertEqual(setup.install_wrapper(bd), w)
        self.assertEqual(setup.resolve_root.__name__, "resolve_root")
        w.write_text("#!/bin/sh\necho mine\n")
        with self.assertRaises(setup.SetupError):
            setup.install_wrapper(bd)
        w.unlink()
        os.symlink(str(MAILBOX_BIN), str(w))  # the old symlink install is replaced
        self.assertFalse(setup.install_wrapper(bd).is_symlink())
        self.assertTrue(setup.remove_wrapper(bd))
        self.assertFalse(w.exists())


class FakeLaunchctl(object):
    def __init__(self):
        self.calls = []
        self.loaded = False

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "bootstrap":
            self.loaded = True
            return 0, "", ""
        if args[0] == "bootout":
            was, self.loaded = self.loaded, False
            return (0, "", "") if was else (3, "", "Boot-out failed: 3: No such process")
        if args[0] == "print":
            return (0, "state = running", "") if self.loaded else (113, "", "Could not find service")
        return 1, "", "unknown"


class AutostartTests(unittest.TestCase):
    def setUp(self):
        self.home = temp_home(self)
        self.sd = self.home / "state"
        self.lc = FakeLaunchctl()

    def test_on_writes_plist_and_bootstraps_off_removes(self):
        setup.autostart(True, home=self.home, state_dir=self.sd, launchctl=self.lc, uid=501)
        p = self.home / "Library/LaunchAgents/local.mailbox.plist"
        d = plistlib.loads(p.read_bytes())
        self.assertEqual(d["Label"], "local.mailbox")
        self.assertEqual(d["ProgramArguments"], [str(setup.wrapper_path(self.home)), "daemon"])
        self.assertIs(d["RunAtLoad"], True)
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(d["EnvironmentVariables"]["MAILBOX_HOME"], str(self.sd))
        self.assertTrue(setup.wrapper_path(self.home).exists())  # installed on the way
        self.assertIn(("bootstrap", "gui/501", str(p)), self.lc.calls)
        self.assertTrue(setup.autostart_loaded(self.lc, uid=501))
        setup.autostart(True, home=self.home, state_dir=self.sd, launchctl=self.lc, uid=501)  # rerun: bootout first
        self.assertEqual(self.lc.calls[-2][0], "bootout")
        setup.autostart(False, home=self.home, state_dir=self.sd, launchctl=self.lc, uid=501)
        self.assertFalse(p.exists())
        self.assertFalse(self.lc.loaded)
        setup.autostart(False, home=self.home, state_dir=self.sd, launchctl=self.lc, uid=501)  # idempotent

    def test_default_state_dir_has_no_env(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            os.environ.pop("MAILBOX_HOME", None)
            setup.autostart(True, home=self.home, launchctl=self.lc, uid=501)
        d = plistlib.loads((self.home / "Library/LaunchAgents/local.mailbox.plist").read_bytes())
        self.assertNotIn("MAILBOX_HOME", d.get("EnvironmentVariables", {}))

    def test_bootstrap_failure_is_an_error(self):
        lc = lambda *a: (5, "", "Bootstrap failed: 5: Input/output error")  # noqa: E731
        with self.assertRaises(setup.SetupError):
            setup.autostart(True, home=self.home, state_dir=self.sd, launchctl=lc, uid=501)


class ClaudeCodeSetupTests(unittest.TestCase):
    def setUp(self):
        self.home = temp_home(self)

    def plugin(self, modules=("../mailbox/module/register.js",)):
        root = self.home / ".claude/plugins/cache/beware-of-skills/bos/abc"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "mailbox").write_text("")
        (root / "hooks").mkdir()
        (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": list(modules), "hooks": {}}))
        (root / "mailbox" / "module").mkdir(parents=True)
        (root / "mailbox" / "module" / "register.js").write_text("")
        (root / "mailbox" / "VERSION").write_text(VERSION + "\n")
        f = self.home / ".claude/plugins/installed_plugins.json"
        f.write_text(json.dumps({"version": 2, "plugins": {"bos@beware-of-skills": [{"installPath": str(root)}]}}))
        return root

    def test_installed(self):
        self.plugin()
        ok, lines = setup.setup_claude_code(self.home)
        self.assertTrue(ok, lines)
        self.assertFalse((self.home / ".claude/settings.json").exists())  # writes nothing

    def test_not_installed_says_what_to_run(self):
        ok, lines = setup.setup_claude_code(self.home)
        self.assertFalse(ok)
        self.assertIn("claude plugin install bos@beware-of-skills", "\n".join(lines))

    def test_module_not_listed(self):
        self.plugin(modules=())
        ok, lines = setup.setup_claude_code(self.home)
        self.assertFalse(ok)
        self.assertIn("module", "\n".join(lines))


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.home = temp_home(self)
        self.sd = self.home / "st"
        self.cx = self.home / ".codex"
        self.lc = FakeLaunchctl()
        self.path = str(self.home / ".local" / "bin") + ":/usr/bin"

    def doctor(self, status="none", plugin_version=VERSION):
        root = ClaudeCodeSetupTests.plugin.__get__(self)()  # same fake plugin
        (root / "mailbox" / "VERSION").write_text(plugin_version + "\n")
        st = {"pid": 7, "version": VERSION, "codex": {"socket": "/s", "connected": True, "followed": 2}}
        if isinstance(status, dict):
            st.update(status)
        with mock.patch.object(setup.client, "ping", return_value=None if status is None else st):
            return {c.name: c for c in setup.doctor(
                home=self.home, state_dir=self.sd, codex_home=self.cx, launchctl=self.lc, path=self.path, uid=501
            )}

    def test_all_good(self):
        setup.setup_codex(self.cx, remove=False, home=self.home, run=fake_codex_list())
        setup.autostart(True, home=self.home, state_dir=self.sd, launchctl=self.lc, uid=501)
        checks = self.doctor()
        self.assertEqual(
            list(checks),
            ["wrapper", "plugin", "server", "version", "autostart", "codex daemon", "codex mcp", "codex hooks"],
        )
        bad = [c for c in checks.values() if not c.ok]
        self.assertEqual(bad, [])

    def test_everything_missing(self):
        checks = self.doctor(status=None)
        for name in ("wrapper", "server", "version", "autostart", "codex daemon", "codex mcp", "codex hooks"):
            self.assertFalse(checks[name].ok, name)
        self.assertTrue(checks["plugin"].ok)

    def test_version_mismatch_and_codex_not_followed(self):
        checks = self.doctor(status={"version": "0.0.9", "codex": {"socket": "/s", "connected": False, "followed": 0}},
                             plugin_version="0.2.0")
        self.assertFalse(checks["version"].ok)
        self.assertIn("0.0.9", checks["version"].detail)
        self.assertIn("0.2.0", checks["version"].detail)
        self.assertFalse(checks["codex daemon"].ok)

    def test_wrapper_not_on_path(self):
        setup.install_wrapper(self.home / ".local" / "bin")
        self.path = "/usr/bin"
        self.assertFalse(self.doctor()["wrapper"].ok)

    def test_cli_exit_code(self):
        out, err = io.StringIO(), io.StringIO()
        env = {"HOME": str(self.home), "MAILBOX_HOME": str(self.sd), "CODEX_HOME": str(self.cx), "PATH": "/usr/bin"}
        with mock.patch.dict(os.environ, env), mock.patch.object(setup, "run_launchctl", self.lc):
            rc = cli.main(["doctor"], out=out, err=err, state_dir=self.sd)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out.getvalue())


class HookArgvTests(unittest.TestCase):
    def test_malformed_hook_argv_exits_0(self):
        env = dict(os.environ, MAILBOX_HOME=str(temp_home(self) / "s"))
        for argv in (["hook"], ["hook", "codex", "Stop", "extra", "--bogus"], ["hook", "--x"]):
            r = subprocess.run([sys.executable, str(MAILBOX_BIN)] + argv, env=env, input="", capture_output=True,
                               text=True, timeout=10)
            self.assertEqual((r.returncode, r.stdout), (0, ""), (argv, r.stderr))

    def test_stdin_read_has_a_timeout(self):
        r, w = os.pipe()  # never written, never closed: a read would block forever
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        f = os.fdopen(os.dup(r), "rb")
        self.addCleanup(f.close)
        t = time.monotonic()
        self.assertEqual(hook.read_payload(f, timeout=0.3), {})
        self.assertLess(time.monotonic() - t, 1.0)

    def test_stdin_payload_read(self):
        r, w = os.pipe()
        os.write(w, json.dumps({"session_id": "t1"}).encode())
        os.close(w)
        with os.fdopen(r, "rb") as f:
            self.assertEqual(hook.read_payload(f, timeout=1.0), {"session_id": "t1"})
        self.assertEqual(hook.read_payload(io.StringIO('{"a": 1}')), {"a": 1})


class ReexecTests(unittest.TestCase):
    """RF4: a newer module re-execs the server through the wrapper and a queued message survives."""

    def newer_copy(self, home: Path, version: str) -> Path:
        root = home / "bos-new"
        (root / "bin").mkdir(parents=True)
        shutil.copy(str(MAILBOX_BIN), str(root / "bin" / "mailbox"))
        shutil.copytree(
            str(BOS / "mailbox"), str(root / "mailbox"),
            ignore=shutil.ignore_patterns("__pycache__", "tests", "module", "fixtures"),
        )
        (root / "mailbox" / "VERSION").write_text(version + "\n")
        return root

    def test_newer_module_reexecs_and_queued_message_is_delivered(self):
        home = temp_home(self)
        sd = home / "s"
        new = self.newer_copy(home, "0.2.0")
        w = setup.install_wrapper(home / ".local" / "bin")
        env = dict(os.environ, HOME=str(home), MAILBOX_HOME=str(sd), MAILBOX_ROOT=str(new),
                   CODEX_CONTROL_SOCKET=str(home / "no-codex.sock"))
        p = subprocess.Popen(
            [sys.executable, "-c", helpers.SPAWN, helpers.PKG, str(sd),
             repr({"reexec": [str(w), "daemon"], "codex_socket": str(home / "no-codex.sock")})],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.addCleanup(helpers.kill, p)
        st = wait_for(lambda: client.ping(sd), timeout=10)
        self.assertIsNotNone(st)
        self.assertEqual(st["version"], VERSION)
        token = (sd / "token").read_text().strip()

        def register(port, version):
            body = {"session_id": "A", "harness": "claude-code", "cwd": "/w/alpha", "load_id": "L1", "protocol": 1,
                    "module_version": version}
            return tcp(port, token, "POST", "/m/register", body)

        self.assertEqual(register(st["port"], VERSION)[0], 200)
        reader = helpers.StreamReader(client.stream("A", "L1", state_dir=sd))
        client.call("POST", "/send", {"to": "alpha", "text": "survive the update"}, state_dir=sd)
        self.assertTrue(wait_for(lambda: reader.messages(), timeout=5))
        mid = reader.messages()[0]["id"]  # handed out, never reported: still the session's to deliver

        code, r = register(st["port"], "0.2.0")
        self.assertEqual(code, 200, r)
        new_st = wait_for(lambda: (client.ping(sd) or {}).get("version") == "0.2.0" and client.ping(sd), timeout=15)
        self.assertTrue(new_st, p.stderr.read1(4096) if p.poll() is not None else "server did not come back")
        self.assertEqual(new_st["pid"], p.pid)  # the same process, exec'd
        self.assertIsNone(p.poll())
        self.assertEqual(register(new_st["port"], "0.2.0")[0], 200)  # no second re-exec for the same version
        again = helpers.StreamReader(client.stream("A", "L1", state_dir=sd))
        self.assertTrue(wait_for(lambda: again.messages(), timeout=5))
        self.assertEqual(again.messages()[0]["id"], mid)
        self.assertEqual(again.messages()[0]["text"], "survive the update")
        self.assertEqual(client.ping(sd)["pid"], p.pid)
        log = (sd / "daemon.log").read_text()
        self.assertIn("re-exec", log)

    def test_server_started_in_the_reexec_gap_does_not_win(self):
        """Minor 5 / live reexec: a module's `daemon --detach` landing while the server re-execs used to take
        daemon.lock and leave the old version running. The lock is now held across the exec."""
        home = temp_home(self)
        sd = home / "s"
        new = self.newer_copy(home, "0.2.0")
        w = setup.install_wrapper(home / ".local" / "bin")
        slow = home / "slow-reexec"
        slow.write_text("#!/bin/sh\nsleep 1.5\nexec %s daemon\n" % w)
        slow.chmod(0o755)
        env = dict(os.environ, HOME=str(home), MAILBOX_HOME=str(sd), MAILBOX_ROOT=str(new),
                   CODEX_CONTROL_SOCKET=str(home / "no-codex.sock"))
        p = subprocess.Popen(
            [sys.executable, "-c", helpers.SPAWN, helpers.PKG, str(sd),
             repr({"reexec": [str(slow)], "codex_socket": str(home / "no-codex.sock")})],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.addCleanup(helpers.kill, p)
        st = wait_for(lambda: client.ping(sd), timeout=10)
        token = (sd / "token").read_text().strip()
        body = {"session_id": "A", "harness": "claude-code", "cwd": "/w/alpha", "load_id": "L1", "protocol": 1,
                "module_version": "0.2.0"}
        self.assertEqual(tcp(st["port"], token, "POST", "/m/register", body)[0], 200)
        self.assertTrue(wait_for(lambda: client.ping(sd, timeout=0.2) is None, timeout=5))  # in the gap
        rival = subprocess.Popen(
            [sys.executable, "-c", helpers.SPAWN, helpers.PKG, str(sd),
             repr({"reexec": [], "codex_socket": str(home / "no-codex.sock")})],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(helpers.kill, rival)
        self.assertEqual(rival.wait(15), 0)  # it waited for the lock, then found the re-exec'd server
        self.assertIn(b"already running", rival.stderr.read())
        now = client.ping(sd)
        self.assertEqual((now["version"], now["pid"]), ("0.2.0", p.pid))

    def test_reexec_that_does_not_reach_the_version_does_not_loop(self):
        home = temp_home(self)
        sd = home / "s"
        w = setup.install_wrapper(home / ".local" / "bin")
        env = dict(os.environ, HOME=str(home), MAILBOX_HOME=str(sd), MAILBOX_ROOT=str(BOS),
                   CODEX_CONTROL_SOCKET=str(home / "no-codex.sock"))
        p = subprocess.Popen(
            [sys.executable, "-c", helpers.SPAWN, helpers.PKG, str(sd),
             repr({"reexec": [str(w), "daemon"], "codex_socket": str(home / "no-codex.sock")})],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(helpers.kill, p)
        st = wait_for(lambda: client.ping(sd), timeout=10)
        token = (sd / "token").read_text().strip()
        body = {"session_id": "A", "harness": "claude-code", "cwd": "/w", "load_id": "L1", "protocol": 1,
                "module_version": "9.0.0"}
        self.assertEqual(tcp(st["port"], token, "POST", "/m/register", body)[0], 200)
        st2 = wait_for(lambda: (client.ping(sd) or {}).get("port") not in (None, st["port"]) and client.ping(sd),
                       timeout=15)
        self.assertTrue(st2)
        self.assertEqual(st2["version"], VERSION)
        self.assertEqual(tcp(st2["port"], token, "POST", "/m/register", body)[0], 200)
        time.sleep(1.0)
        self.assertEqual(client.ping(sd)["port"], st2["port"])  # not restarted again
        self.assertIn("did not reach 9.0.0", (sd / "daemon.log").read_text())

    def test_in_process_server_without_reexec_ignores_newer_module(self):
        from localmail import server

        d = helpers.tmpdir(self)
        srv = server.Server(d, log=True, reexec=[], codex_socket=str(d.parent / "none.sock"))
        srv.start()
        self.addCleanup(srv.stop)
        body = {"session_id": "A", "harness": "claude-code", "cwd": "/w", "load_id": "L1", "protocol": 1,
                "module_version": "9.0.0"}
        self.assertEqual(tcp(srv.port, srv.token, "POST", "/m/register", body)[0], 200)
        time.sleep(0.5)
        self.assertFalse(srv.stopped.is_set())
        self.assertIsNone(srv.reexec_pending)


class StatusCodexTests(unittest.TestCase):
    def test_status_reports_the_codex_adapter(self):
        from localmail import server

        d = helpers.tmpdir(self)
        srv = server.Server(d, log=True, codex_socket=str(d.parent / "none.sock"))
        srv.start()
        self.addCleanup(srv.stop)
        st = client.call("GET", "/status", state_dir=d)
        self.assertEqual(st["codex"]["socket"], str(d.parent / "none.sock"))
        self.assertIs(st["codex"]["connected"], False)
        self.assertEqual(st["codex"]["followed"], 0)


if __name__ == "__main__":
    unittest.main()
