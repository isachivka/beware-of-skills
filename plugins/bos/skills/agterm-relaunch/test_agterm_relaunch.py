"""Tests for agterm-relaunch against a fake agtermctl.

Screens are built like the real ones read from live panes (the input box between two
rules, the slash menu or the bos/status lines under it); a few real screen tails are
inlined as fixtures.
"""
import importlib.machinery
import json
import os

import pytest

os.environ.setdefault("AGTERM_SOCKET", "/dev/null")
mod = importlib.machinery.SourceFileLoader(
    "agterm_relaunch", os.path.join(os.path.dirname(__file__), "agterm-relaunch")).load_module()

SID = "0d7fc1de-bc54-4ef1-9dfd-c2a7811b56eb"
OTHER = "edee0412-3a36-4f51-8cf8-a817c9d01ff2"
RULE = "─" * 80
NB = "\xa0"
BUILTIN = ("/restart", "Restart Claude Code and keep this session")
GHOST = ("/bos:agterm-restart", "(beware-of-skills) Restart every Claude Code running in "
                                "agterm in place by typing /restart into each one:")
STATUS = "  Some title ➜ {folder} (main) Opus 5.5 ctx:12% effort:medium"
MODES = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 2 agents"

# ---- real screen tails (from live panes, 2026-12-06) -------------------------------

REAL_GHOST_TOP = """\
⏺ Bash(D=/Users/is/.claude/plugins/cache/beware-of-skills/bos/89136fdab73c/skills/agterm-restart; /usr/bin/python3 "$D/agterm-restart" 2>&1 | tail -60)
  ⎿  Interrupted · What should Claude do instead?

{rule}
❯ /restart
{rule}
  ⚠ bos:
  ❯ /bos:agterm-restart                           (beware-of-skills) Restart every Claude Code running in agterm in place by typing /restart into each one:
                                                  claude's built-in /restart saves the session and relaunches itself, resumed, with its original launch flags. Pi…
    /deep-research                                [dynamic workflow] Deep research harness — fan-out web searches, fetch sources, adversarially verify claims,
                                                                     synthesize a cited report.
    /agterm-backup                                Back up and restore agterm sessions across an app/computer restart, resuming each running agent session in its
""".format(rule=RULE)

REAL_BUILTIN_TOP = """\
❯ /restart
  ⎿ {nb}Session resumed

{rule}
❯{nb}/restart
{rule}
  ⚠ bos:
  ❯ /restart                                      Restart Claude Code and keep this session
    /bos:agterm-restart                           (beware-of-skills) Restart every Claude Code running in agterm in place by typing /restart into each one:
                                                  claude's built-in /restart saves the session and relaunches itself, resumed, with its original launch flags. Pi…
    /deep-research                                [dynamic workflow] Deep research harness — fan-out web searches, fetch sources, adversarially verify claims,
""".format(rule=RULE, nb=NB)

REAL_REFUSAL = """\
❯ /restart
  ⎿  Can't restart from here — this session belongs to ~/pdfFiller/jsfiller but is running in ~/pdfFiller/jsfiller/.worktrees/feature-PDFD-1028-font-matching.
     Restart manually with --resume to continue on the latest version.
                                                                    ✔ Update installed · /restart to apply
{rule}
❯
{rule}
  ⚠ lararium: PDFD-1028 worktree  ·  lar v0.12.323 available — lar upgrade
  PDFD-1028 worktree ➜ feature-PDFD-1028-font-matching (feature/PDFD-1028-font-matching-pause) Opus 5.5 ctx:55%
  ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #14000 · ← 2 agents
""".format(rule=RULE)

REAL_BOS_LINE = """\
✻ Churned for 8m 24s · done 0:37

{rule}
❯
{rule}
  ⚠ bos: mailbox: obs-investigate-18-flow-step
  Obs-investigate#18 flow step ➜ fix-autoscroll-null-scroll-el (fix/autoscroll-null-scroll-el) Opus 5.5 ctx:14%
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 2 agents
""".format(rule=RULE)

REAL_BUSY = """\
{rule}
❯
{rule}
  PR #13992 jsfiller ➜ jsfiller-13992 (pr-13992) Opus 5.5 ctx:12% cache:96% $2.73 effort:medium
  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 2 agents
""".format(rule=RULE)


# ---- the fake terminal -------------------------------------------------------------

class Pane:
    """One claude pane as agtermctl sees it: renders a screen, reacts to keystrokes."""

    def __init__(self, sid="AAAA0000-0000-0000-0000-000000000001", pane="left",
                 cwd="/Users/x/proj", claude_id=SID, argv=None, ws="ws", name="sess",
                 builtin=True, ghost=False, update_pending=False, box="", busy=False,
                 bg_work=False, refuse=None, exit_id=None, shell_cwd=None, bos_after=False,
                 builtin_after=True, folder_after=None, narrow=False, status=None,
                 menu_above=False):
        self.sid, self.pane, self.cwd, self.ws, self.name = sid, pane, cwd, ws, name
        self.claude_id = claude_id
        self.argv = argv or ["/Users/x/.local/bin/claude", "--dangerously-skip-permissions"]
        self.fg = list(self.argv)
        self.builtin, self.ghost, self.update_pending = builtin, ghost, update_pending
        self.box, self.busy, self.bg_work, self.refuse = box, busy, bg_work, refuse
        self.exit_id = exit_id or claude_id
        self.shell_cwd = shell_cwd or cwd
        self.bos_after, self.builtin_after = bos_after, builtin_after
        self.folder = os.path.basename(cwd)
        self.folder_after = folder_after
        self.narrow = narrow
        self.menu_above = menu_above
        self.status = status
        self.mode = "prompt"
        self.hist = ["⏺ some earlier answer", ""]
        self.ctrl_c = 0
        self.shell_line = ""
        self.keys = []
        self.events = []

    # what is drawn
    def menu(self):
        rows = []
        if self.ghost:
            rows.append(GHOST)
        if self.builtin:
            rows.append(("/restart", "Restart on next update and keep this session")
                        if self.update_pending else BUILTIN)
        q = self.box[1:]
        return [r for r in rows if q and q in r[0]]

    def drawn_menu(self):
        rows = self.menu() if self.box.startswith("/") else []
        return ["  %s%-46s%s" % ("❯ " if i == 0 else "  ", name, desc)
                for i, (name, desc) in enumerate(rows)]

    def under_box(self):
        if self.drawn_menu() and not self.menu_above:
            return self.drawn_menu()
        out = []
        if self.bos_line:
            out.append("  ⚠ bos: mailbox: something")
        if not self.narrow:
            out.append(self.status or STATUS.format(folder=self.folder))
        out.append(MODES + (" · esc to interrupt" if self.busy else ""))
        return out

    bos_line = False

    def text(self):
        if self.mode == "exited":
            return "\n".join(self.hist + [
                "", "Resume this session with:", "claude --resume %s" % self.exit_id, "",
                "➜  %s git:(main) %s" % (os.path.basename(self.shell_cwd), self.shell_line)])
        if self.mode == "dialog":
            return "\n".join(self.hist + [
                "", " Background work is running", "", " ❯ 1. Stay", "   2. Exit anyway"])
        above = self.drawn_menu() if self.menu_above else []
        # the menu covers the last lines of the conversation, it does not push them up
        shown = self.hist[:len(self.hist) - len(above)] if above else self.hist
        return "\n".join(shown + above + [RULE, "❯" + NB + self.box, RULE]
                         + self.under_box())

    # keystrokes
    def type(self, s):
        self.keys.append(s)
        if self.mode == "exited":
            self.shell_line += s
            if s.endswith("\r"):
                self.run_shell(self.shell_line[:-1])
            return
        if self.mode == "dialog":
            if s == "\x1b":
                self.mode = "prompt"
                self.events.append("stay")
            return
        if s == "\x15":
            self.box = ""
        elif s == "\x1b":
            self.busy = False
        elif s == "\x03":
            self.ctrl_c += 1
            if self.ctrl_c >= 2 and self.box == "":
                if self.bg_work:
                    self.mode = "dialog"
                else:
                    self.mode = "exited"
                    self.fg = ["-zsh"]
                    self.events.append("exited")
        elif s == "\r":
            self.enter()
        else:
            self.ctrl_c = 0
            self.box += s

    def enter(self):
        menu = self.menu() if self.box.startswith("/") else []
        if menu:
            name, _ = menu[0]
            self.events.append("enter:" + name)
            self.hist.append("❯ " + self.box)
            self.box = ""
            if name != "/restart":
                self.hist.append("  ⎿  skill ran")  # the thing that must never happen
                return
            if self.refuse:
                self.hist.append("  ⎿  " + self.refuse)
                return
            self.hist.append("  ⎿ " + NB + "Session resumed")
            self.after_restart()
        else:
            self.events.append("enter-without-menu:" + self.box)
            self.box = ""

    def after_restart(self):
        self.builtin = self.builtin_after
        self.ghost = False
        self.bos_line = self.bos_after
        if self.folder_after:
            self.folder = self.folder_after

    def run_shell(self, line):
        self.events.append("shell:" + line)
        self.shell_line = ""
        if "--resume" in line:
            import shlex
            self.fg = shlex.split(line)
            self.mode = "prompt"
            self.hist.append("  ⎿ resumed")
            self.after_restart()


class Fake:
    def __init__(self, panes):
        self.panes = panes

    def find(self, args):
        sid = args[args.index("--target") + 1]
        pane = args[args.index("--pane") + 1]
        return next(p for p in self.panes if p.sid == sid and p.pane == pane)

    def ctl(self, *args, check=True):
        if args[:2] == ("window", "list"):
            return json.dumps({"result": {"windows": [{"id": "W1"}]}})
        if args[0] == "tree":
            sessions = {}
            for p in self.panes:
                s = sessions.setdefault(p.sid, {"id": p.sid, "name": p.name, "_ws": p.ws})
                if p.pane == "left":
                    s.update(foreground=p.fg, cwd=p.cwd)
                    if p.busy:
                        s.update(status="active", statusPane="left")
                else:
                    s.update(hasSplit=True, splitForeground=p.fg, splitCwd=p.cwd)
            wss = {}
            for s in sessions.values():
                wss.setdefault(s.pop("_ws"), []).append(s)
            return json.dumps({"result": {"tree": {"workspaces": [
                {"name": n, "sessions": ss} for n, ss in wss.items()]}}})
        if args[:2] == ("session", "text"):
            return self.find(args).text()
        if args[:2] == ("session", "type"):
            self.find(args).type(args[-1])
            return ""
        return ""


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("CLAUDECODE", "AGTERM_SESSION_ID", "AGTERM_PANE"):
        monkeypatch.delenv(k, raising=False)
    live = tmp_path / "live"
    live.mkdir()
    projects = tmp_path / "projects"
    monkeypatch.setattr(mod._fork, "LIVE_DIR", str(live))
    monkeypatch.setattr(mod, "PROJECTS", str(projects))
    monkeypatch.setattr(mod, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(mod, "LOCAL_CLAUDE", "/Users/x/.local/bin/claude")
    clock = Clock()
    monkeypatch.setattr(mod, "time", clock)

    class Env:
        def setup(self, *panes, record=True, transcript_cwd=None):
            for p in panes:
                if record:
                    (live / ("%s-%s.json" % (p.sid.upper(), p.pane))).write_text(json.dumps(
                        {"agent": "claude", "claude_session_id": p.claude_id}))
                slug = mod.re.sub(r"[^A-Za-z0-9]", "-", transcript_cwd or p.cwd)
                d = projects / slug
                d.mkdir(parents=True, exist_ok=True)
                (d / (p.claude_id + ".jsonl")).write_text("{}\n")
            self.fake = Fake(list(panes))
            monkeypatch.setattr(mod, "ctl", self.fake.ctl)
            return self.fake

        def run(self, *argv):
            monkeypatch.setattr(mod.sys, "argv", ["agterm-relaunch", *argv])
            return mod.main()

    e = Env()
    e.clock, e.tmp, e.monkeypatch = clock, tmp_path, monkeypatch
    return e


def typed(p):
    return [k for k in p.keys]


# ---- rule 1: Enter only on the highlighted built-in --------------------------------

def test_real_screen_ghost_skill_on_top_is_not_builtin():
    name, desc = mod.menu_top(REAL_GHOST_TOP)
    assert name == GHOST[0] and desc.startswith(GHOST[1] + " claude's built-in")
    assert not mod.is_builtin(*mod.menu_top(REAL_GHOST_TOP))
    assert mod.composer(REAL_GHOST_TOP) == "/restart"


def test_real_screen_builtin_on_top():
    name, desc = mod.menu_top(REAL_BUILTIN_TOP)
    assert mod.is_builtin(name, desc)
    assert mod.composer(REAL_BUILTIN_TOP) == "/restart"


REAL_NARROW_MENU = """\
❯ /restart
  ⎿ {nb}Session resumed

{rule}
❯{nb}/restart
{rule}
  ❯ /restart          Restart Claude Code
                      and keep this session
    …-selftest-ghost  Test skill for
                      agterm-relaunch self…
    /deep-research    [dynamic workflow] De
                                         e…
""".format(rule="─" * 45, nb=NB)


def test_real_narrow_menu_wraps_the_description():
    rows = mod.menu_rows(REAL_NARROW_MENU)
    assert rows[0] == (True, "/restart", "Restart Claude Code and keep this session")
    assert rows[1][1] == "…-selftest-ghost"
    assert mod.is_builtin(*mod.menu_top(REAL_NARROW_MENU))


def test_narrow_menu_with_cut_ghost_on_top_is_not_builtin():
    text = REAL_NARROW_MENU.replace("  ❯ /restart          Restart Claude Code",
                                    "    /restart          Restart Claude Code").replace(
        "    …-selftest-ghost", "  ❯ …-selftest-ghost")
    assert mod.menu_top(text)[0] == "…-selftest-ghost"
    assert not mod.is_builtin(*mod.menu_top(text))
    assert mod.builtin_listed(text)


# claude 2.1.356 draws the menu over the lines above the box, the status line stays below
REAL_MENU_ABOVE = """\
❯ /restart
  ⎿ {nb}Session resumed

  ❯ /restart                                             Restart Claude Code and keep this session
    /deep-research                                       [dynamic workflow] Deep research harness — fan-out web searches, fetch sources, adversarially verify
                                                                            claims, synthesize a cited report.
    /anthropic-skills:deep-research                      Use this skill when the user's prompt requires (1) researching a topic across multiple sources, comparing
                                                         options or alternatives, analyzing trends or history, understanding markets or industries, or reviewing …
{rule}
❯{nb}/restart
{rule}
  ➜ proj (main) Opus 5.5 effort:medium
  ⏵⏵ bypass permissions on (shift+tab to cycle)
""".format(rule=RULE, nb=NB)


def test_real_menu_above_the_box():
    assert mod.is_builtin(*mod.menu_top(REAL_MENU_ABOVE))
    assert [r[1] for r in mod.menu_rows(REAL_MENU_ABOVE)] == [
        "/restart", "/deep-research", "/anthropic-skills:deep-research"]
    assert mod.builtin_listed(REAL_MENU_ABOVE)
    assert mod.history(REAL_MENU_ABOVE) == ["❯ /restart", "  ⎿ " + NB + "Session resumed"]


def test_menu_text_in_the_conversation_is_not_the_menu():
    # no slash command in the box: rows above it are conversation
    text = REAL_MENU_ABOVE.replace("❯" + NB + "/restart", "❯" + NB)
    assert mod.menu_rows(text) == []
    assert "  ❯ /restart" in "\n".join(mod.history(text))
    # a quoted menu the real one is drawn right under: which row is highlighted is unclear
    row = "  ❯ /restart          Restart Claude Code and keep this session\n"
    real = "  ❯ /bos:agterm-restart          Restart every Claude Code\n"
    text = row + real + "%s\n❯%s/restart\n%s\n" % (RULE, NB, RULE)
    assert mod.menu_top(text) == (None, None)


# a renamed session has its name (and sometimes the effort) in the top rule of the box
@pytest.mark.parametrize("title", ["Flows engine", "● high · /effort  Factum"])
def test_titled_rule_is_the_top_of_the_box(title):
    top = "─" * 60 + " " + title + " ─"
    def box(s):
        return "⏺ hi\n\n%s\n❯%s%s\n%s\n  x ➜ proj (main)\n" % (top, NB, s, RULE)
    assert mod.composer(box("")) == ""
    assert mod.composer(box("a draft")) == "a draft"
    assert mod.history(box("")) == ["⏺ hi"]
    assert mod.is_builtin(*mod.menu_top(REAL_MENU_ABOVE.replace(RULE, top, 1)))


@pytest.mark.parametrize("ghost", [False, True])
def test_menu_above_relaunches(env, ghost):
    p = Pane(menu_above=True, ghost=ghost)
    env.setup(p)
    assert env.run() == 0
    if ghost:
        assert "exited" in p.events and not any(e.startswith("enter:") for e in p.events)
    else:
        assert p.events == ["enter:/restart"]


def test_menu_above_after_an_earlier_restart_waits_for_the_new_one(env, capsys):
    p = Pane(menu_above=True)
    p.hist = ["❯ /restart", "  ⎿ " + NB + "Session resumed", "  a line the menu covers"]
    p.enter = lambda: setattr(p, "box", "")         # Enter closes the menu, nothing restarts
    env.setup(p)
    assert env.run() == 1
    assert "no 'Session resumed'" in capsys.readouterr().out


def test_update_pending_description_is_builtin():
    assert mod.is_builtin("/restart", "Restart on next update and keep this session")
    assert not mod.is_builtin("/restart", "Restarts every agterm session")
    assert not mod.is_builtin("/restart-all", "Restart Claude Code and keep this session")


def test_builtin_highlighted_restarts_in_place(env, capsys):
    p = Pane()
    env.setup(p)
    assert env.run() == 0
    assert p.events == ["enter:/restart"]
    assert "built-in /restart" in capsys.readouterr().out
    assert p.box == ""


def test_ghost_ranked_above_builtin_never_gets_enter(env, capsys):
    p = Pane(ghost=True)
    env.setup(p)
    assert env.run() == 0
    assert not any(e.startswith("enter:") for e in p.events)
    assert "exited" in p.events
    out = capsys.readouterr().out
    assert "exit + --resume" in out and "OK" in out


def test_update_pending_variant_gets_enter(env):
    p = Pane(update_pending=True)
    env.setup(p)
    assert env.run() == 0
    assert p.events == ["enter:/restart"]


# ---- rule 2: exit + resume ---------------------------------------------------------

def test_no_builtin_uses_exit_and_resume_with_original_flags(env):
    p = Pane(builtin=False, argv=["/Users/x/.local/bin/claude", "--model", "opus", "--model",
                                  "opus", "--allowed-tools", "A", "--allowed-tools", "B",
                                  "--allowed-tools", "A", "--dangerously-skip-permissions",
                                  "--continue", "a prompt"])
    env.setup(p)
    assert env.run() == 0
    shell = [e for e in p.events if e.startswith("shell:")]
    assert shell == ["shell:/Users/x/.local/bin/claude --resume %s --model opus "
                     "--allowed-tools A --allowed-tools B --dangerously-skip-permissions" % SID]
    # the input was cleared before Ctrl+C: /restart never got an Enter
    assert "\x15" in p.keys and p.keys.index("\x15") < p.keys.index("\x03")


def test_background_work_dialog_chooses_stay_and_skips(env, capsys):
    p = Pane(builtin=False, bg_work=True)
    env.setup(p)
    assert env.run() == 0
    assert p.events == ["stay"]
    assert p.mode == "prompt"
    out = capsys.readouterr().out
    assert "SKIP" in out and "background work" in out


def test_resume_id_mismatch_stops_with_claude_exited(env, capsys):
    p = Pane(builtin=False, exit_id=OTHER)
    q = Pane(sid="BBBB0000-0000-0000-0000-000000000002", name="second")
    env.setup(p, q)
    assert env.run() == 1
    out = capsys.readouterr().out
    assert "STOP" in out and OTHER in out and SID in out and "Resume by hand" in out
    assert p.mode == "exited" and not [e for e in p.events if e.startswith("shell:")]
    assert q.keys == []          # rule 8: the run stops at the first STOP


def test_shell_prompt_in_another_folder_stops(env, capsys):
    p = Pane(builtin=False, shell_cwd="/Users/x/elsewhere")
    env.setup(p)
    assert env.run() == 1
    out = capsys.readouterr().out
    assert "does not show the folder" in out and "cd /Users/x/proj && " in out


def test_expected_id_falls_back_to_argv_resume(env):
    local = env.tmp / "claude"
    local.write_text("#!/bin/sh\n")
    local.chmod(0o755)
    env.monkeypatch.setattr(mod, "LOCAL_CLAUDE", str(local))
    p = Pane(builtin=False, argv=["claude", "--resume", SID, "--effort", "high"])
    env.setup(p, record=False)
    assert env.run() == 0
    # a bare `claude` comes back as ~/.local/bin/claude, not through the shell's PATH
    assert [e for e in p.events if e.startswith("shell:")] == [
        "shell:%s --resume %s --effort high" % (local, SID)]


def test_no_known_id_skips_without_typing(env, capsys):
    p = Pane(argv=["claude"])
    env.setup(p, record=False)
    assert env.run() == 0
    assert p.keys == [] and "no session id known" in capsys.readouterr().out


def test_relaunch_argv_zsh_launcher_and_binary():
    argv = mod.claude_argv(["zsh", "-lc", 'claude --dangerously-skip-permissions --model opus '
                            '"$(cat ~/.brief.md)"; exec zsh -l'])
    cmd, dropped = mod.relaunch_argv(argv, SID)
    assert cmd[1:] == ["--resume", SID, "--dangerously-skip-permissions", "--model", "opus"]
    assert dropped == ["$(cat ~/.brief.md)"]


def test_relaunch_argv_keeps_absolute_binary_and_drops_session_pickers():
    cmd, _ = mod.relaunch_argv(["/opt/bin/claude", "--resume", OTHER, "--fork-session", "-c",
                                "--settings", "/s.json", "--mcp-config", "/m.json",
                                "--add-dir", "/a", "--add-dir", "/b", "--add-dir", "/a",
                                "--permission-mode", "bypassPermissions", "--effort", "low",
                                "--session-id", OTHER, "-w", "tree"], SID)
    assert cmd == ["/opt/bin/claude", "--resume", SID, "--settings", "/s.json",
                   "--mcp-config", "/m.json", "--add-dir", "/a", "--add-dir", "/b",
                   "--permission-mode", "bypassPermissions", "--effort", "low"]


def test_versioned_binary_relaunches_through_local_bin(monkeypatch):
    monkeypatch.setattr(mod, "LOCAL_CLAUDE", "/nonexistent/claude")
    argv = mod.claude_argv(["/Users/is/.local/share/claude/versions/2.1.280", "--verbose"])
    assert mod.relaunch_argv(argv, SID)[0] == ["claude", "--resume", SID, "--verbose"]


def test_exit_info_waits_for_the_shell_prompt():
    assert mod.exit_info("Resume this session with:\nclaude --resume %s" % SID) is None
    got = mod.exit_info("bye\nResume this session with:\nclaude --resume %s\n\n"
                        "➜  proj git:(main)" % SID)
    assert got == (SID, "➜  proj git:(main)")


def test_non_claude_panes_are_ignored():
    assert mod.claude_argv(["codex", "--yolo"]) is None
    assert mod.claude_argv(["zsh", "-lc", "make test"]) is None
    assert mod.claude_argv(None) is None


# ---- rule 3: conversation folder != pane folder -------------------------------------

def test_transcript_in_another_folder_is_skipped_untouched(env, capsys):
    p = Pane(cwd="/Users/x/repo/.worktrees/feat")
    env.setup(p, transcript_cwd="/Users/x/repo")
    assert env.run() == 0
    assert p.keys == []
    out = capsys.readouterr().out
    assert "conversation belongs to -Users-x-repo" in out


def test_project_slug_replaces_slash_dot_underscore():
    assert "-Users-x-repo--worktrees-my-feat" in mod.project_slugs("/Users/x/repo/.worktrees/my_feat")


def test_real_refusal_text_is_read():
    assert mod.refusal(REAL_REFUSAL).startswith("Can't restart from here")


def test_refusal_after_enter_skips_and_leaves_claude_running(env, capsys):
    p = Pane(refuse="Can't restart from here — this session belongs to ~/a but is running in ~/b.")
    env.setup(p)
    assert env.run() == 0
    out = capsys.readouterr().out
    assert "SKIP" in out and "Can't restart from here" in out
    assert p.mode == "prompt" and "exited" not in p.events


# ---- rule 4: leftovers in the input box ----------------------------------------------

@pytest.mark.parametrize("left", ["/restart", "/restart///", "/bos:agterm-restart",
                                  "/restart/restart", "/restart/"])
def test_residue_is_cleared(env, left):
    p = Pane(box=left)
    env.setup(p)
    assert env.run() == 0
    assert p.keys[0] == "\x15"
    assert p.events == ["enter:/restart"]


@pytest.mark.parametrize("draft", ["half a thought", "/restart now please", "restart",
                                   "/review"])
def test_real_draft_is_never_touched(env, capsys, draft):
    p = Pane(box=draft)
    env.setup(p)
    assert env.run() == 0
    assert p.keys == [] and p.box == draft
    assert "unsent text" in capsys.readouterr().out


# ---- rule 5: busy --------------------------------------------------------------------

def test_real_busy_screen():
    assert mod.busy(REAL_BUSY)
    assert not mod.busy(REAL_BOS_LINE)


def test_busy_pane_is_skipped(env, capsys):
    p = Pane(busy=True)
    env.setup(p)
    assert env.run() == 0
    assert p.keys == [] and "busy" in capsys.readouterr().out


def test_busy_flag_interrupts_first(env):
    p = Pane(busy=True)
    env.setup(p)
    assert env.run("--busy") == 0
    assert p.keys[0] == "\x1b" and p.events == ["enter:/restart"]


# ---- rule 6: narrow panes ------------------------------------------------------------

def test_truncated_folder_is_accepted():
    line = "  Obs-investigate#18 flow step ➜ fix-autos…"
    assert mod.folder_shown(line, "/w/fix-autoscroll-null-scroll-el") is True
    assert mod.folder_shown(line, "/w/other") is False
    assert mod.folder_shown("  title ➜ …", "/w/x") is None
    assert mod.folder_shown(None, "/w/x") is None


def test_real_status_line_folder():
    assert mod.folder_shown(mod.status_line(REAL_BOS_LINE),
                            "/w/fix-autoscroll-null-scroll-el") is True


def test_truncated_description_prefix():
    assert mod.is_builtin("/restart", "Restart Claude…")
    assert mod.is_builtin("/restart", "Restart on n…")
    assert not mod.is_builtin("/restart", "Restart…")
    assert not mod.is_builtin("/restart", "Restarts every…")


def test_narrow_pane_with_truncated_status_relaunches(env, capsys):
    p = Pane(cwd="/w/fix-autoscroll-null-scroll-el",
             status="  Obs-investigate#18 flow step ➜ fix-autos…")
    env.setup(p)
    assert env.run() == 0
    assert "folder shown" in capsys.readouterr().out


def test_narrow_pane_without_status_line(env, capsys):
    p = Pane(builtin=False, narrow=True)
    env.setup(p)
    assert env.run() == 0
    assert "checked at the shell prompt" in capsys.readouterr().out


# ---- rule 7: verification after the relaunch ---------------------------------------

def test_real_bos_line_is_seen():
    assert mod.bos_warning(REAL_BOS_LINE) == "⚠ bos: mailbox: obs-investigate-18-flow-step"


def test_bos_line_after_relaunch_stops(env, capsys):
    p = Pane(bos_after=True)
    env.setup(p)
    assert env.run() == 1
    assert "bos warning" in capsys.readouterr().out


def test_builtin_missing_after_relaunch_stops(env, capsys):
    p = Pane(builtin=False, builtin_after=False)
    env.setup(p)
    assert env.run() == 1
    out = capsys.readouterr().out
    assert "no built-in /restart" in out
    assert p.box == ""          # the check's /restart was cleared


def test_wrong_folder_after_relaunch_stops(env, capsys):
    p = Pane(folder_after="elsewhere")
    env.setup(p)
    assert env.run() == 1
    assert "does not show the folder" in capsys.readouterr().out


def test_verification_types_and_clears_restart(env):
    p = Pane()
    env.setup(p)
    env.run()
    assert p.keys[-2:] == ["/restart", "\x15"]


# ---- rule 8: one at a time, stop on the first STOP ----------------------------------

def test_panes_go_one_by_one_and_stop_halts(env, capsys):
    a = Pane(sid="A0000000-0000-0000-0000-000000000001", name="a")
    b = Pane(sid="B0000000-0000-0000-0000-000000000002", name="b", bos_after=True)
    c = Pane(sid="C0000000-0000-0000-0000-000000000003", name="c")
    env.setup(a, b, c)
    assert env.run() == 1
    assert a.events == ["enter:/restart"] and b.events == ["enter:/restart"]
    assert c.keys == []
    assert "STOPPED" in capsys.readouterr().out


# ---- rule 9: anti-loop guards ---------------------------------------------------------

def test_second_run_within_ten_minutes_is_refused(env, capsys):
    p = Pane()
    env.setup(p)
    assert env.run() == 0
    n = len(p.keys)
    env.clock.now += 300
    assert env.run() == 2
    assert len(p.keys) == n
    assert "already ran" in capsys.readouterr().out
    assert env.run("--force") == 0


def test_run_allowed_after_ten_minutes(env):
    p = Pane()
    env.setup(p)
    assert env.run() == 0
    env.clock.now += 601
    assert env.run() == 0


def test_from_claude_without_yes_prints_plan_only(env, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    p = Pane()
    env.setup(p)
    assert env.run() == 2
    assert p.keys == []
    out = capsys.readouterr().out
    assert "PLAN" in out and "--yes" in out
    assert env.run("--yes") == 0
    assert p.events == ["enter:/restart"]


def test_from_claude_yes_without_recent_plan_prints_plan(env, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    p = Pane()
    env.setup(p)
    assert env.run("--yes") == 2
    assert p.keys == []


def test_own_pane_is_never_typed_into(env, monkeypatch, capsys):
    p = Pane()
    monkeypatch.setenv("AGTERM_SESSION_ID", p.sid.lower())
    monkeypatch.setenv("AGTERM_PANE", "left")
    env.setup(p)
    assert env.run() == 0
    assert p.keys == [] and "runs agterm-relaunch" in capsys.readouterr().out


# ---- rule 10: dry run ---------------------------------------------------------------

def test_dry_run_types_nothing_and_prints_the_plan(env, capsys):
    a = Pane(name="ok")
    b = Pane(sid="B0000000-0000-0000-0000-000000000002", name="wt",
             cwd="/Users/x/repo/.worktrees/f", claude_id=OTHER)
    env.setup(a)                                     # a's transcript under its own folder
    env.setup(a, b, transcript_cwd="/Users/x/repo")  # b's under the repo root
    assert env.run("--dry-run") == 0
    assert a.keys == [] and b.keys == []
    out = capsys.readouterr().out
    assert "decided at run time" in out
    assert "folder /Users/x/proj" in out and SID in out
    assert "conversation belongs to" in out


def test_hard_skips_builtin(env):
    p = Pane()
    env.setup(p)
    assert env.run("--hard") == 0
    assert "exited" in p.events and not any(e.startswith("enter:") for e in p.events)


def test_match_filters(env):
    a = Pane(ws="relaunch-selftest")
    b = Pane(sid="B0000000-0000-0000-0000-000000000002", ws="Main")
    env.setup(a, b)
    assert env.run("--match", "relaunch-selftest") == 0
    assert a.events and b.keys == []


# ---- screen parsing basics --------------------------------------------------------

def test_composer_empty_and_draft():
    assert mod.composer("x\n%s\n❯\xa0\n%s\n  ➜ life" % (RULE, RULE)) == ""
    assert mod.composer("%s\n❯\n%s" % (RULE, RULE)) == ""
    assert mod.composer('%s\n❯\xa0Try "fix lint errors"\n%s' % (RULE, RULE)) == ""
    assert mod.composer("%s\n❯\xa0half\n  two\n%s" % (RULE, RULE)) == "half\n  two"
    assert mod.composer("➜  ~ ") is None


def test_restarted_needs_the_last_echo_to_be_restart():
    assert mod.restarted(["❯ /restart", "  ⎿ \xa0Session resumed"])
    assert not mod.restarted(["❯ /restart", "  ⎿ \xa0Session resumed", "❯ hello", "⏺ hi"])
    assert not mod.restarted(["❯ /restart"])


REAL_BG_REFUSAL_BEFORE = """\
✻ Churned for 3s · done 1:42 · 1 shell still
  running

{rule}
❯{nb}/restart
{rule}
  ❯ /restart          Restart Claude Code
                      and keep this session
""".format(rule="─" * 45, nb=NB)

REAL_BG_REFUSAL_AFTER = """\
✻ Churned for 3s · done 1:42

❯ /restart
  ⎿  Can't restart while work is running in
     the background. Wait for it to finish or
     stop it in /tasks, then try again.

{rule}
❯ 
{rule}
  Pong reply ➜ a Haiku 5.5 ctx:8% cache:10…
  ⏵⏵ bypass permissions on · 1 shell · ← 2…
""".format(rule="─" * 45)


def test_real_wrapped_refusal_even_when_earlier_lines_rewrap():
    before, after = mod.history(REAL_BG_REFUSAL_BEFORE), mod.history(REAL_BG_REFUSAL_AFTER)
    assert after[:len(before)] != before          # claude re-wrapped a line above
    assert mod.restart_echoes(after) > mod.restart_echoes(before)
    assert mod.refused_after_last_echo(after) == (
        "Can't restart while work is running in the background. Wait for it to finish or "
        "stop it in /tasks, then try again.")
    assert not mod.restarted(after)
