"""`mailbox selftest`: the unit tests, or with --live the regression suite on real Claude Code and Codex
sessions inside agterm.

The live suite works in a workspace of its own (`mailbox-selftest`), starts every session it talks to, reads
and types only into those, and closes the workspace at the end (unless --keep). Two modes:

- installed (default): the installed wrapper, server, bos plugin and Codex setup;
- --dev: nothing installed is used or changed. A server from this checkout with its own MAILBOX_HOME, Claude
  started with `--plugin-dir <this checkout>` (a --plugin-dir plugin overrides the installed one of the same
  name), MAILBOX_HOME passed to the sessions. Scenarios that need the installed Codex MCP server or hooks are
  reported SKIP. The dev server's Codex adapter follows the real Codex daemon, as the product does; it
  delivers only to threads the suite started.

Each scenario prints PASS / FAIL / SKIP and the report (with screen excerpts) goes to
<state>/selftest/<timestamp>.md. Exit 0 only if nothing failed.
"""
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import VERSION, client, codex, frames, paths, setup, version_tuple

WORKSPACE = "mailbox-selftest"
SCENARIO_TIMEOUT = 120.0
CLAUDE_MODEL = "haiku"
CLAUDE_TOOLS = ["mcp__bos__mailbox_send", "mcp__bos__mailbox_sessions", "mcp__bos__mailbox_name",
                "mcp__bos__mailbox_tag"]
LAR_SEND_TOOL = "mcp__lararium__send"  # allowed too, for the side-by-side scenario
SETTLE = 10.0  # after the expected answer: nothing more may arrive
PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent  # plugins/bos
# A turn that keeps a Claude busy for ~30-60 s without any tool.
BUSY_PROMPT = "Without using any tools, write every integer from 1 to 1500 in English words, separated by commas, nothing else."


class Skip(Exception):
    pass


class Failed(Exception):
    pass


class Aborted(BaseException):
    """SIGTERM / SIGHUP: stop the scenarios, still clean up and write the report."""


class Budget(object):
    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds

    def left(self) -> float:
        return self.deadline - time.monotonic()


CODEX_SETTLE = 3  # polls (1 s apart) of a dialog-free Codex prompt before the suite types


def wait_until(what: str, fn: Callable, budget: Budget, timeout: float = SCENARIO_TIMEOUT, every: float = 1.0):
    """fn() until it returns something truthy; Failed after timeout (or when the scenario's budget runs out)."""
    end = time.monotonic() + max(0.0, min(timeout, budget.left()))
    while True:
        v = fn()
        if v:
            return v
        if time.monotonic() >= end:
            raise Failed("timed out waiting for %s" % what)
        time.sleep(every)


def squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def tail(text: str, n: int = 14) -> str:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


# ---- agterm --------------------------------------------------------------------------


class Agterm(object):
    """agtermctl, restricted to the sessions this suite created."""

    def __init__(self):
        self.sock = os.environ.get("AGTERM_SOCKET")
        self.window = os.environ.get("AGTERM_WINDOW_ID")
        self.bin = shutil.which("agtermctl") or "/opt/homebrew/bin/agtermctl"
        self.mine = set()  # session ids
        self.workspace = None  # type: Optional[str]

    def run(self, *args, check=True) -> str:
        argv = [self.bin] + list(args)
        if self.sock:
            argv += ["--socket", self.sock]
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if check and p.returncode != 0:
            raise Failed("agtermctl %s: %s" % (" ".join(args[:2]), (p.stderr or p.stdout).decode().strip()))
        return p.stdout.decode("utf-8", "replace")

    def new_workspace(self) -> str:
        args = ["workspace", "new", WORKSPACE, "--collapsed"]
        if self.window:
            args += ["--window", self.window]
        self.workspace = self.run(*args).strip().splitlines()[-1].strip()
        return self.workspace

    def new_session(self, name: str, cwd: str, command: str) -> str:
        if self.workspace is None:
            self.new_workspace()
        args = ["session", "new", "--workspace", self.workspace, "--no-select", "--cwd", cwd, "--name", name,
                "--command", command]
        if self.window:
            args += ["--window", self.window]
        sid = self.run(*args).strip().splitlines()[-1].strip()
        self.mine.add(sid)
        return sid

    def _own(self, sid: str) -> None:
        if sid not in self.mine:
            raise RuntimeError("selftest touches only its own sessions")

    def _w(self) -> list:
        return ["--window", self.window] if self.window else []

    def split(self, sid: str) -> None:
        self._own(sid)
        self.run("session", "split", "on", "--target", sid, *self._w())

    def type(self, sid: str, text: str, pane: Optional[str] = None) -> None:
        self._own(sid)
        args = ["session", "type", text, "--target", sid] + self._w()
        if pane:
            args += ["--pane", pane]
        self.run(*args)

    def prompt(self, sid: str, text: str, pane: Optional[str] = None) -> None:
        """One line of input, then Enter on its own (a TUI may treat a fast newline as a paste)."""
        self.type(sid, text, pane)
        time.sleep(0.6)
        self.type(sid, "\r", pane)

    def text(self, sid: str, pane: Optional[str] = None, all_: bool = True) -> str:
        self._own(sid)
        args = ["session", "text", "--target", sid] + self._w()
        if all_:
            args.append("--all")
        if pane:
            args += ["--pane", pane]
        try:
            return self.run(*args)
        except (Failed, subprocess.TimeoutExpired):
            return ""

    def close(self, sid: str) -> None:
        if sid in self.mine:
            self.run("session", "close", "--target", sid, *self._w(), check=False)
            self.mine.discard(sid)

    def close_all(self) -> None:
        for sid in list(self.mine):
            self.close(sid)
        if self.workspace:
            self.run("workspace", "delete", "--target", self.workspace, *self._w(), check=False)
            self.workspace = None


# ---- harness records -----------------------------------------------------------------------


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def claude_prompts(session_id: str) -> List[str]:
    """Texts of the prompts a Claude Code session got from plugins, oldest first (its transcript)."""
    out = []
    for f in claude_home().glob("projects/*/%s.jsonl" % session_id):
        for line in f.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") != "user" or not isinstance(row.get("pluginPrompt"), dict):
                continue
            out.append(str(row["pluginPrompt"].get("text") or ""))
    return out


def claude_turn_inputs(session_id: str) -> List[str]:
    """The model-facing text of each plugin-prompt turn (the wrapper Claude Code puts around it)."""
    out = []
    for f in claude_home().glob("projects/*/%s.jsonl" % session_id):
        for line in f.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "user" and isinstance(row.get("pluginPrompt"), dict):
                c = (row.get("message") or {}).get("content")
                out.append(c if isinstance(c, str) else json.dumps(c))
    return out


def claude_tool_inputs(session_id: str, tool: str) -> List[dict]:
    """Inputs of the calls a Claude Code session made to one tool (its transcript)."""
    out = []
    for f in claude_home().glob("projects/*/%s.jsonl" % session_id):
        for line in f.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content") if row.get("type") == "assistant" else None
            for c in content if isinstance(content, list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == tool:
                    out.append(c.get("input") or {})
    return out


def claude_raw(session_id: str) -> str:
    return "".join(f.read_text(errors="replace") for f in claude_home().glob("projects/*/%s.jsonl" % session_id))


def codex_user_texts(thread_id: str) -> List[str]:
    """Texts of the user messages of a Codex thread (its rollout file)."""
    home = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
    out = []
    for f in home.glob("sessions/*/*/*/rollout-*%s.jsonl" % thread_id):
        for line in f.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            p = row.get("payload") or {}
            if row.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user":
                out.append("".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict)))
    return out


# ---- the run ------------------------------------------------------------------------------


class Pane(object):
    def __init__(self, label: str, kind: str, agterm_id: str, cwd: str, pane: Optional[str] = None):
        self.label = label
        self.kind = kind  # claude | codex | codex-hooked
        self.agterm_id = agterm_id
        self.cwd = cwd
        self.pane = pane
        self.sid = None  # type: Optional[str]
        self.name = None  # type: Optional[str]


class Run(object):
    def __init__(self, dev: bool, keep: bool, out):
        self.dev = dev
        self.keep = keep
        self.out = out
        self.tag = secrets.token_hex(2)
        self.base = Path(tempfile.mkdtemp(prefix="mbst-"))
        self.ag = Agterm()
        self.panes = {}  # type: Dict[str, Pane]
        self.claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        self.codex = shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")
        self.lar = shutil.which("lar") or (os.path.expanduser("~/.local/bin/lar")
                                           if os.access(os.path.expanduser("~/.local/bin/lar"), os.X_OK) else None)
        if dev:
            self.sd = self.base / "state"
            self.home = self.base / "home"
            self.plugin = PLUGIN_ROOT
            self.next_plugin = self.base / "bos-next"  # RF4: a copy with a newer VERSION
            self.wrapper = setup.install_wrapper(self.home / ".local" / "bin")  # a private wrapper, not ~/.local/bin
            self.server_env = dict(
                os.environ, MAILBOX_HOME=str(self.sd), HOME=str(self.home), MAILBOX_ROOT=str(self.next_plugin),
                CODEX_CONTROL_SOCKET=codex.default_socket_path(),
            )
            self.mailbox_bin = str(PLUGIN_ROOT / "bin" / "mailbox")
        else:
            self.sd = paths.state_dir()
            self.home = Path(os.path.expanduser("~"))
            self.plugin = None
            self.next_plugin = None
            self.wrapper = setup.wrapper_path(self.home)
            self.server_env = dict(os.environ)
            self.mailbox_bin = str(self.wrapper) if self.wrapper.exists() else (shutil.which("mailbox") or "mailbox")

    # ---- server ----------------------------------------------------------------

    def server_start(self) -> None:
        p = subprocess.run([self.mailbox_bin, "daemon", "--detach"], env=self.server_env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        if client.ping(self.sd) is None:
            raise Failed("mailbox server did not start: %s" % p.stdout.decode().strip())

    def server_stop(self) -> None:
        if client.ping(self.sd) is not None:
            client.call("POST", "/shutdown", {}, state_dir=self.sd)
        end = time.monotonic() + 10
        while client.ping(self.sd, timeout=0.5) is not None and time.monotonic() < end:
            time.sleep(0.1)

    def server_restart(self) -> str:
        """Restart the server; installed with the LaunchAgent loaded, through launchd (as the person's setup does)."""
        if not self.dev and setup.autostart_loaded(setup.run_launchctl):
            p = subprocess.run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), setup.LABEL)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            if p.returncode != 0:
                raise Failed("launchctl kickstart failed: %s" % p.stdout.decode().strip())
            end = time.monotonic() + 15
            while client.ping(self.sd, timeout=0.5) is None and time.monotonic() < end:
                time.sleep(0.2)
            return "launchctl kickstart -k"
        self.server_stop()
        self.server_start()
        return "stop + daemon --detach"

    def queued(self, sid: str) -> Dict[str, str]:
        """message id -> state of what the server still holds for a session (its persisted queue)."""
        d = paths.read_json(self.sd / "sessions" / ("%s.json" % sid), {}) or {}
        return {m.get("id"): m.get("state") for m in d.get("queue") or [] if isinstance(m, dict)}

    def status(self) -> dict:
        return client.call("GET", "/status", state_dir=self.sd)

    def sessions(self) -> List[dict]:
        try:
            return client.call("GET", "/sessions", state_dir=self.sd)["sessions"]
        except client.ClientError:
            return []

    def session(self, sid: str) -> Optional[dict]:
        return next((s for s in self.sessions() if s["id"] == sid), None)

    def by_cwd(self, cwd: str, harness: str) -> Optional[dict]:
        want = os.path.realpath(cwd)
        for s in self.sessions():
            if s["harness"] == harness and s.get("live", True) and os.path.realpath(s.get("cwd") or "") == want:
                return s
        return None

    def name(self, ref: str, new: str) -> str:
        return client.call("POST", "/name", {"ref": ref, "name": new}, state_dir=self.sd)["name"]

    def cli_send(self, to: str, text: str) -> dict:
        return client.call("POST", "/send", {"to": to, "text": text}, state_dir=self.sd)

    def log(self) -> str:
        try:
            return (self.sd / "daemon.log").read_text(errors="replace")
        except OSError:
            return ""

    # ---- sessions ---------------------------------------------------------------

    def folder(self, name: str) -> str:
        d = self.base / name
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    def claude_argv(self, plugin_dir: Optional[Path] = None) -> List[str]:
        argv = [self.claude, "--model", CLAUDE_MODEL, "--permission-mode", "default",
                "--allowedTools", ",".join(CLAUDE_TOOLS + ([LAR_SEND_TOOL] if self.lar else []))]
        plugin_dir = plugin_dir or self.plugin
        if plugin_dir is not None:
            argv += ["--plugin-dir", str(plugin_dir)]
        return argv

    def env_prefix(self) -> List[str]:
        # no pane id: the scenarios check hand-set and title names, which a tab's name would hide
        return ["env", "-u", "AGTERM_PANE_ID"] + (["MAILBOX_HOME=%s" % self.sd] if self.dev else [])

    def login_cmd(self, argv: List[str]) -> str:
        # the GUI PATH is minimal: run through a login shell, then exec the harness
        return "/bin/zsh -lc %s" % shlex.quote("exec " + " ".join(shlex.quote(a) for a in argv))

    def start_claude(self, label: str, folder: Optional[str] = None, plugin_dir: Optional[Path] = None,
                     budget: Optional[Budget] = None) -> Pane:
        cwd = self.folder(folder or "%s-%s" % (label, self.tag))
        argv = self.env_prefix() + self.claude_argv(plugin_dir)
        aid = self.ag.new_session("st-" + label, cwd, self.login_cmd(argv))
        p = Pane(label, "claude", aid, cwd)
        self.panes[label] = p
        self.wait_claude(p, budget or Budget(SCENARIO_TIMEOUT))
        return p

    def wait_claude(self, p: Pane, budget: Budget) -> None:
        def ready():
            screen = self.ag.text(p.agterm_id, p.pane, all_=False)
            if "trust this folder" in screen or "Do you trust" in screen:
                # newer Claude Code puts the cursor on "No, exit": move it to "Yes" before confirming
                cur = [ln for ln in screen.splitlines() if "❯" in ln and ("No" in ln or "Yes" in ln)]
                if cur and "Yes" not in cur[-1]:
                    self.ag.type(p.agterm_id, "\x1b[B", p.pane)
                    return None
                self.ag.type(p.agterm_id, "\r", p.pane)
                return None
            s = self.by_cwd(p.cwd, "claude-code")
            return s if s and "❯" in screen else None

        s = wait_until("%s (Claude) to register" % p.label, ready, budget, timeout=60)
        p.sid, p.name = s["id"], s["name"]

    def start_codex(self, label: str, budget: Budget, hooked: bool = False, split_of: Optional[Pane] = None) -> Pane:
        cwd = self.folder("%s-%s" % (label, self.tag))
        argv = [self.codex, "--dangerously-bypass-approvals-and-sandbox"]
        if hooked:
            # any -c: Codex runs its own server in the terminal. A real key: Codex 0.180 exits on an unknown one
            argv += ["-c", 'shell_environment_policy.set.MAILBOX_SELFTEST="1"']
        if split_of is None:
            aid = self.ag.new_session("st-" + label, cwd, self.login_cmd(["env", "-u", "AGTERM_PANE_ID"] + argv))
            p = Pane(label, "codex-hooked" if hooked else "codex", aid, cwd)
        else:
            self.ag.split(split_of.agterm_id)
            time.sleep(1.0)
            line = "cd %s && exec %s" % (shlex.quote(cwd), " ".join(shlex.quote(a) for a in argv))
            self.ag.prompt(split_of.agterm_id, line, "right")
            p = Pane(label, "codex", split_of.agterm_id, cwd, pane="right")
        self.panes[label] = p
        self.wait_codex_prompt(p, budget)
        # a fresh thread is followed (daemon) or announced (hooks) once it has its first prompt
        self.ag.prompt(p.agterm_id, "Reply with exactly the word READY and nothing else. Do not run any tools.", p.pane)
        s = wait_until("%s (Codex) to register" % label, lambda: self.by_cwd(cwd, p.kind), budget, timeout=60)
        p.sid, p.name = s["id"], s["name"]
        wait_until("%s to finish its first turn" % label,
                   lambda: (self.session(p.sid) or {}).get("activity") == "idle", budget, timeout=60)
        return p

    def wait_codex_prompt(self, p: Pane, budget: Budget, settle: int = CODEX_SETTLE, every: float = 1.0) -> None:
        """Until Codex shows its prompt with no dialog over it for `settle` polls in a row: a dialog that opens a
        moment after the prompt (the update offer of Codex 0.166) would otherwise take the suite's first prompt,
        and its Enter picks "Update now"."""
        quiet = [0]

        def ready():
            screen = self.ag.text(p.agterm_id, p.pane, all_=False)
            key = codex_screen_key(screen)
            if key is not None:
                self.ag.type(p.agterm_id, key, p.pane)
                quiet[0] = 0
                return False
            quiet[0] = quiet[0] + 1 if codex_screen_ready(screen) else 0
            return quiet[0] >= settle

        wait_until("%s (Codex) prompt" % p.label, ready, budget, timeout=60, every=every)

    def rename(self, p: Pane, new: str) -> None:
        p.name = self.name(p.sid, new)

    def ask_claude_to_send(self, p: Pane, sends: List[tuple]) -> None:
        """Have Claude call the mailbox send tool once per (to, text), in that order."""
        if len(sends) == 1:
            to, text = sends[0]
            line = 'Call the tool mcp__bos__mailbox_send exactly once with to="%s" and text="%s".' % (to, text)
        else:
            calls = "; then ".join('to="%s" and text="%s"' % s for s in sends)
            line = "Call the tool mcp__bos__mailbox_send %d times, one call right after the other: first with %s." % (
                len(sends), calls)
        self.ag.prompt(p.agterm_id, line + " Call no other tool. Then answer with the single word SENT.", p.pane)

    def replies(self, to: Pane, sender: str, token: Optional[str] = None) -> List[str]:
        """Replies a session got from sender (optionally only those containing token)."""
        head = "Reply from %s via mailbox:" % sender
        if to.kind == "claude":
            texts = claude_prompts(to.sid)
        else:
            texts = codex_user_texts(to.sid)
        return [t for t in texts if t.startswith(head) and (token is None or token in t)]

    def messages(self, to: Pane, sender: str, token: Optional[str] = None) -> List[str]:
        head = "Message from %s via mailbox:" % sender
        texts = claude_prompts(to.sid) if to.kind == "claude" else codex_user_texts(to.sid)
        return [t for t in texts if head in t and (token is None or token in t)]

    def wait_idle(self, p: Pane, budget: Budget, timeout: float = 90) -> None:
        wait_until("%s to be idle" % p.label,
                   lambda: (self.session(p.sid) or {}).get("activity") == "idle", budget, timeout=timeout)

    def exactly_once(self, what: str, count: Callable[[], int], ev: List[str], budget: Budget, n: int = 1) -> None:
        """After the expected arrival: wait SETTLE, then nothing more may have arrived."""
        time.sleep(max(0.0, min(SETTLE, budget.left() - 1)))
        got = count()
        ev.append("%s after %.0f s settle: %d" % (what, SETTLE, got))
        if got != n:
            raise Failed("%s: %d, expected exactly %d" % (what, got, n))

    def screen(self, p: Pane, n: int = 14) -> str:
        return tail(self.ag.text(p.agterm_id, p.pane), n)

    def close(self, p: Pane) -> None:
        if p.pane is None:
            self.ag.close(p.agterm_id)


def token(word: str) -> str:
    return "%s%04d" % (word.upper(), secrets.randbelow(10000))


def echo(tok: str) -> str:
    return "Reply with exactly this word and nothing else: %s" % tok


# ---- scenarios ----------------------------------------------------------------------------
# Each takes (run, budget, ev) where ev is a list of evidence strings; returns a one-line result or raises
# Skip / Failed. They share the sessions A, B (Claude) and X (Codex on the daemon) the fixtures start.


def fx_a(r: Run, b: Budget) -> Pane:
    if "a" not in r.panes:
        p = r.start_claude("a", budget=b)
        r.rename(p, "st-a-%s" % r.tag)
    return r.panes["a"]


def fx_b(r: Run, b: Budget) -> Pane:
    if "b" not in r.panes:
        p = r.start_claude("b", budget=b)
        r.rename(p, "st-b-%s" % r.tag)
    return r.panes["b"]


def fx_x(r: Run, b: Budget) -> Pane:
    if "x" not in r.panes:
        p = r.start_codex("x", b)
        r.rename(p, "st-x-%s" % r.tag)
    return r.panes["x"]


def needs_installed(r: Run, what: str) -> None:
    if r.dev:
        raise Skip("needs the installed setup (%s); runs in the default mode" % what)


def sc_register(r: Run, b: Budget, ev: List[str]) -> str:
    """Register and names: Claude and Codex sessions appear with provisional names, then take explicit ones."""
    a = r.start_claude("a", budget=b)
    want = os.path.basename(a.cwd)
    if a.name != want:
        raise Failed("Claude provisional name %r, expected the folder name %r" % (a.name, want))
    x = r.start_codex("x", b)
    ev.append("provisional: claude %s, codex %s" % (a.name, x.name))
    r.rename(a, "st-a-%s" % r.tag)
    r.rename(x, "st-x-%s" % r.tag)
    fx_b(r, b)
    rows = {s["id"]: s for s in r.sessions()}
    for p, harness in ((a, "claude-code"), (r.panes["b"], "claude-code"), (x, "codex")):
        s = rows.get(p.sid)
        if s is None or s["name"] != p.name or s["harness"] != harness or not s.get("live"):
            raise Failed("%s not listed as %s/%s: %r" % (p.label, p.name, harness, s))
        ev.append("%s %s %s %s" % (s["name"], s["harness"], s["activity"], s["cwd"]))
    return "3 sessions registered; explicit names held"


def sc_doctor_server(r: Run, b: Budget, ev: List[str]) -> str:
    """doctor: server, version and Codex daemon checks against the running server."""
    fx_x(r, b)
    checks = {c.name: c for c in setup.doctor(state_dir=r.sd, launchctl=setup.run_launchctl)}
    for c in checks.values():
        ev.append("%s %s  %s" % ("ok  " if c.ok else "FAIL", c.name, c.detail))
    bad = [n for n in ("server", "version", "codex daemon") if not checks[n].ok]
    if bad:
        raise Failed("doctor: %s failed" % ", ".join(bad))
    if "0 threads" in checks["codex daemon"].detail:
        raise Failed("doctor: the Codex adapter follows no thread while the suite's Codex runs")
    return "server, version, codex daemon ok"


def sc_doctor_module(r: Run, b: Budget, ev: List[str]) -> str:
    """doctor's plugin/module check agrees with a Claude session that actually loaded the module."""
    needs_installed(r, "doctor checks the installed bos plugin")
    a = fx_a(r, b)
    checks = {c.name: c for c in setup.doctor(state_dir=r.sd, launchctl=setup.run_launchctl)}
    for c in checks.values():
        ev.append("%s %s  %s" % ("ok  " if c.ok else "FAIL", c.name, c.detail))
    if not checks["plugin"].ok:
        raise Failed("doctor plugin: %s" % checks["plugin"].detail)
    if r.session(a.sid) is None:
        raise Failed("doctor says the module is listed, but the suite's Claude did not register")
    return "module listed and loaded (a Claude session registered through it)"


def sc_claude_to_codex(r: Run, b: Budget, ev: List[str]) -> str:
    """Claude -> idle Codex and the answer back."""
    a, x = fx_a(r, b), fx_x(r, b)
    r.wait_idle(x, b)
    tok = token("kiwi")
    r.ask_claude_to_send(a, [(x.name, echo(tok))])
    wait_until("the message at %s" % x.name, lambda: r.messages(x, a.name, tok), b, timeout=60)
    got = wait_until("the reply at %s" % a.name, lambda: r.replies(a, x.name), b, timeout=60)
    ev.append("A got: %r" % got[-1])
    ev.append("X screen:\n" + r.screen(x))
    if tok not in got[-1]:
        raise Failed("reply without the token: %r" % got[-1])
    r.exactly_once("replies from X at A", lambda: len(r.replies(a, x.name, tok)), ev, b)
    return "Codex answered %s; the answer came back to Claude once" % tok


def sc_codex_to_claude(r: Run, b: Budget, ev: List[str]) -> str:
    """Codex -> idle Claude (through the Codex MCP tool) and the answer back."""
    needs_installed(r, "the Codex MCP server `mailbox`")
    a, x = fx_a(r, b), fx_x(r, b)
    r.wait_idle(a, b)
    r.wait_idle(x, b)
    tok = token("plum")
    r.ag.prompt(x.agterm_id, 'Use the mailbox MCP tool "send" exactly once with to="%s" and text="%s". '
                'Then answer with the single word SENT.' % (a.name, echo(tok)), x.pane)
    wait_until("the message at %s" % a.name, lambda: r.messages(a, x.name, tok), b, timeout=60)
    got = wait_until("the reply at %s" % x.name, lambda: r.replies(x, a.name), b, timeout=60)
    ev.append("X got: %r" % got[-1])
    if tok not in got[-1]:
        raise Failed("reply without the token: %r" % got[-1])
    return "Claude answered %s; the answer came back to Codex" % tok


def sc_claude_to_claude(r: Run, b: Budget, ev: List[str]) -> str:
    """Claude <-> Claude; the receiver's turn input is exactly our framed text inside Claude Code's wrapper,
    so a normal delivered message gets its real answer, never the merged notice."""
    a, bb = fx_a(r, b), fx_b(r, b)
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    tok = token("pear")
    r.ask_claude_to_send(a, [(bb.name, echo(tok))])
    got = wait_until("the reply at %s" % a.name, lambda: r.replies(a, bb.name), b, timeout=90)
    inputs = [t for t in claude_turn_inputs(bb.sid) if tok in t]
    ev.append("B's turn input (Claude Code's wrapper): %r" % (inputs[-1] if inputs else None))
    ev.append("A got: %r" % got[-1])
    if frames.MERGED_NOTICE in got[-1]:
        raise Failed("a lone delivered message got the merged notice: the wrapper no longer matches")
    if tok not in got[-1]:
        raise Failed("reply without the token: %r" % got[-1])
    return "real answer %s came back (not the merged notice)" % tok


def sc_no_loop(r: Run, b: Budget, ev: List[str]) -> str:
    """No loop after a reply: the reply's turn sends nothing back."""
    a, bb = fx_a(r, b), fx_b(r, b)
    before_a = len(r.replies(a, bb.name))
    before_b = len(r.replies(bb, a.name)) + len(r.messages(bb, a.name))
    tok = token("fig")
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    r.ask_claude_to_send(a, [(bb.name, echo(tok))])
    wait_until("the reply at %s" % a.name, lambda: r.replies(a, bb.name, tok), b, timeout=90)
    r.wait_idle(a, b)
    time.sleep(min(15.0, max(0.0, b.left() - 5)))
    after_a = len(r.replies(a, bb.name))
    after_b = len(r.replies(bb, a.name)) + len(r.messages(bb, a.name))
    ev.append("A replies from B: %d -> %d; B got from A: %d -> %d" % (before_a, after_a, before_b, after_b))
    if r.replies(bb, a.name):
        raise Failed("B got a reply from A: a reply was answered")
    if after_a - before_a != 1 or after_b - before_b != 1:
        raise Failed("expected exactly one message and one reply")
    return "one message, one reply, nothing more after 15 s"


def sc_rename(r: Run, b: Budget, ev: List[str]) -> str:
    """Rename and send by the new name."""
    a, bb = fx_a(r, b), fx_b(r, b)
    old = bb.name
    r.rename(bb, "st-b2-%s" % r.tag)
    listed = [s["name"] for s in r.sessions()]
    if bb.name not in listed or old in listed:
        raise Failed("after rename the list shows %r" % listed)
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    tok = token("lime")
    r.ask_claude_to_send(a, [(bb.name, echo(tok))])
    got = wait_until("the reply from the new name", lambda: r.replies(a, bb.name, tok), b, timeout=90)
    ev.append("%s -> %s; A got %r" % (old, bb.name, got[-1]))
    r.exactly_once("replies by the new name at A", lambda: len(r.replies(a, bb.name, tok)), ev, b)
    return "renamed %s -> %s; a message by the new name was answered" % (old, bb.name)


def sc_two_quick(r: Run, b: Budget, ev: List[str]) -> str:
    """RF2: two quick messages -> two separate replies."""
    a, bb = fx_a(r, b), fx_b(r, b)
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    t1, t2 = token("one"), token("two")
    r.ask_claude_to_send(a, [(bb.name, echo(t1)), (bb.name, echo(t2))])
    got = wait_until("two replies", lambda: len(r.replies(a, bb.name, t1) + r.replies(a, bb.name, t2)) >= 2 and
                     (r.replies(a, bb.name, t1), r.replies(a, bb.name, t2)), b, timeout=100)
    ev.append("replies: %r / %r" % (got[0][-1], got[1][-1]))
    merged = [t for t in r.replies(a, bb.name) if frames.MERGED_NOTICE in t]
    if merged or not got[0] or not got[1]:
        raise Failed("expected two separate answers, got merged notices %r" % merged)
    if any(t1 in t and t2 in t for t in got[0] + got[1]):
        raise Failed("one turn answered both messages")
    r.exactly_once("replies at A for both tokens",
                   lambda: len(r.replies(a, bb.name, t1)) + len(r.replies(a, bb.name, t2)), ev, b, n=2)
    return "each message got its own reply (%s, %s)" % (t1, t2)


def sc_busy(r: Run, b: Budget, ev: List[str]) -> str:
    """Claude -> busy target: queued with a note, delivered once the turn ends."""
    a, bb = fx_a(r, b), fx_b(r, b)
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    r.ag.prompt(bb.agterm_id, BUSY_PROMPT, bb.pane)
    wait_until("B running", lambda: (r.session(bb.sid) or {}).get("activity") == "running", b, timeout=30,
               every=0.3)
    tok = token("date")
    r.ask_claude_to_send(a, [(bb.name, echo(tok))])
    note = "queued: %s is in the middle of a turn" % bb.name
    wait_until("the busy note in A's tool result", lambda: note in claude_raw(a.sid), b, timeout=40)
    got = wait_until("the reply after B's turn", lambda: r.replies(a, bb.name, tok), b, timeout=110)
    ev.append("A was told: %r; then got %r" % (note, got[-1]))
    r.exactly_once("replies after the busy turn at A", lambda: len(r.replies(a, bb.name, tok)), ev, b)
    return "queued with the busy note, delivered and answered after the turn"


def sc_restart(r: Run, b: Budget, ev: List[str]) -> str:
    """Server restart mid-queue: a message held for a busy Claude is delivered exactly once afterwards."""
    bb = fx_b(r, b)
    r.wait_idle(bb, b)
    r.ag.prompt(bb.agterm_id, BUSY_PROMPT, bb.pane)
    wait_until("B running", lambda: (r.session(bb.sid) or {}).get("activity") == "running", b, timeout=30,
               every=0.3)
    tok = token("melon")
    mid = r.cli_send(bb.name, "Say only: %s" % tok)["message_id"]
    pid0 = r.status()["pid"]
    time.sleep(2)
    # the restart must happen mid-queue: still held by the server, B still in its turn
    held = r.queued(bb.sid).get(mid)
    act = (r.session(bb.sid) or {}).get("activity")
    ev.append("before the restart: message %s %s, B %s" % (mid, held, act))
    if held not in ("queued", "at-session") or act != "running":
        raise Failed("not mid-queue at the restart (message %s, B %s)" % (held, act))
    how = r.server_restart()
    pid1 = r.status()["pid"]
    ev.append("server pid %s -> %s (%s)" % (pid0, pid1, how))
    wait_until("B registered again", lambda: (r.session(bb.sid) or {}).get("live"), b, timeout=30)
    wait_until("the message at B", lambda: r.messages(bb, "mailbox", tok), b, timeout=100)
    r.wait_idle(bb, b, timeout=60)
    if pid0 == pid1:
        raise Failed("the server did not restart")
    r.exactly_once("the message at B", lambda: len(r.messages(bb, "mailbox", tok)), ev, b)
    return "delivered exactly once after the restart"


def codex_screen_key(screen: str) -> Optional[str]:
    """The key that dismisses a Codex startup dialog on this screen, or None when there is none."""
    if "Update available" in screen and "Skip" in screen:
        return "\x1b"  # never update from the suite
    low = screen.lower()
    if "need review before" in low or "trust all" in low or "hooks need review" in low:
        return "\x1b"  # the hooks review: trusting hooks is the person's call, and "t" there trusts them all
    if "trust the contents of this directory" in screen or "Do you trust" in screen:
        return "\r"
    return None


def codex_screen_ready(screen: str) -> bool:
    """Codex shows its prompt and no startup dialog (a dialog's list cursor is a "›" too)."""
    return codex_screen_key(screen) is None and "OpenAI Codex" in screen and "›" in screen


def sc_hooked_refused(r: Run, b: Budget, ev: List[str]) -> str:
    """In-terminal Codex: registered through our Codex hooks (codex-hooked), and a message to it is refused."""
    needs_installed(r, "our entries in ~/.codex/hooks.json")
    p = r.start_codex("h", b, hooked=True)
    s = r.session(p.sid)
    ev.append("listed: %r" % s)
    if not s or s["harness"] != "codex-hooked":
        raise Failed("in-terminal Codex not listed as codex-hooked: %r" % s)
    try:
        r.cli_send(p.name, "hello")
    except client.ClientError as e:
        ev.append("refused: %s" % e)
        if "cannot reach it" not in str(e):
            raise Failed("refused with another reason: %s" % e)
        r.close(p)
        return "Codex honoured our hooks; delivery refused with the reason"
    raise Failed("a message to an in-terminal Codex was accepted")


def sc_clear(r: Run, b: Budget, ev: List[str]) -> str:
    """/clear: the session registers again under its new id and still receives."""
    bb = fx_b(r, b)
    r.wait_idle(bb, b)
    old = bb.sid
    r.ag.prompt(bb.agterm_id, "/clear", bb.pane)
    s = wait_until("a new id for B's folder", lambda: (lambda s: s if s and s["id"] != old else None)(
        r.by_cwd(bb.cwd, "claude-code")), b, timeout=40)
    bb.sid, bb.name = s["id"], s["name"]
    gone = r.session(old)
    ev.append("id %s -> %s (name %s); old listed: %r" % (old, bb.sid, bb.name, gone))
    if gone is not None:
        raise Failed("the old id is still listed")
    if bb.name != os.path.basename(bb.cwd):
        raise Failed("the new id is named %r, expected the folder name %r (no old title, no -2)"
                     % (bb.name, os.path.basename(bb.cwd)))
    r.rename(bb, "st-b3-%s" % r.tag)
    tok = token("kale")
    wait_until("B's stream", lambda: "no message stream" not in _try_send(r, bb.name, "Say only: %s" % tok), b,
               timeout=20)
    wait_until("the message at the new id", lambda: r.messages(bb, "mailbox", tok), b, timeout=60)
    r.exactly_once("the message at the new id", lambda: len(r.messages(bb, "mailbox", tok)), ev, b)
    return "re-registered as %s and received" % bb.name


def _try_send(r: Run, to: str, text: str) -> str:
    try:
        r.cli_send(to, text)
        return "sent"
    except client.ClientError as e:
        return str(e)


def sc_codex_routing(r: Run, b: Budget, ev: List[str]) -> str:
    """Codex daemon notifications: after the adapter left the thread, a delivery re-subscribes and the turn's
    completion and answer arrive; status changes reach us after that."""
    a, x = fx_a(r, b), fx_x(r, b)
    r.wait_idle(a, b)
    r.wait_idle(x, b)
    def has_left():
        # the last thing the adapter did with X: left it (not followed again, no delivery since)
        marks = [ln for ln in r.log().splitlines()
                 if x.sid in ln and re.search(r"codex: (left|following|message \S+ taken by) ", ln)]
        return bool(marks) and "codex: left " in marks[-1]

    wait_until("the adapter to leave X (30 s free)", has_left, b, timeout=60)
    tok = token("pea")
    seen = []

    def watch():
        act = (r.session(x.sid) or {}).get("activity")
        if act and (not seen or seen[-1] != act):
            seen.append(act)
        return r.replies(a, x.name, tok)

    r.ask_claude_to_send(a, [(x.name, echo(tok))])
    wait_until("the reply after re-subscribing", watch, b, timeout=60, every=0.3)
    ev.append("X activity while delivering: %s" % " -> ".join(seen))
    if "running" not in seen:
        raise Failed("no running status seen for the delivered turn")
    seen[:] = []
    r.ag.prompt(x.agterm_id, "Reply with exactly the word DONE and nothing else. Do not run any tools.", x.pane)
    wait_until("a status change for a turn typed in Codex", lambda: watch() is not None and "running" in seen, b,
               timeout=30, every=0.3)
    ev.append("X activity for a typed turn: %s" % " -> ".join(seen))
    return "left, re-subscribed, answer arrived; status changes reach us"


def sc_pair(r: Run, b: Budget, ev: List[str]) -> str:
    """The codex-peer pair: Claude left, Codex (daemon) right in one split session, named <p>-claude/<p>-codex."""
    left = r.start_claude("pair", budget=b)
    right = r.start_codex("pair-codex", b, split_of=left)
    prefix = "pair-%s" % r.tag
    r.rename(left, prefix + "-claude")
    r.rename(right, prefix + "-codex")
    tok = token("kiwano")
    r.ask_claude_to_send(left, [(right.name, echo(tok))])
    got = wait_until("the reply in the left pane", lambda: r.replies(left, right.name, tok), b, timeout=60)
    ev.append("left got %r" % got[-1])
    ev.append("right pane:\n" + r.screen(right))
    r.exactly_once("replies at the left pane", lambda: len(r.replies(left, right.name, tok)), ev, b)
    return "%s asked %s in the split and got the answer" % (left.name, right.name)


def sc_cyrillic(r: Run, b: Budget, ev: List[str]) -> str:
    """RF5: a Cyrillic folder keeps its letters in the name; messages reach it by a Cyrillic name."""
    a = fx_a(r, b)
    p = r.start_claude("cyr", folder="почта-%s" % r.tag, budget=b)
    ev.append("provisional name %r" % p.name)
    if p.name != "почта-%s" % r.tag:
        raise Failed("provisional name %r, expected %r" % (p.name, "почта-%s" % r.tag))
    r.rename(p, "ящик-%s" % r.tag)
    r.wait_idle(a, b)
    tok = token("beet")
    r.ask_claude_to_send(a, [(p.name, echo(tok))])
    got = wait_until("the reply from the Cyrillic name", lambda: r.replies(a, p.name, tok), b, timeout=90)
    ev.append("A got %r" % got[-1])
    r.exactly_once("replies from the Cyrillic name at A", lambda: len(r.replies(a, p.name, tok)), ev, b)
    r.close(p)
    return "named %s, answered %s" % (p.name, tok)


def _bumped(v: str) -> str:
    t = version_tuple(v) or (0, 0, 0)
    return "%d.%d.%d" % (t[0], t[1], t[2] + 1)


def sc_reexec(r: Run, b: Budget, ev: List[str]) -> str:
    """RF4: a Claude with a newer plugin makes the server re-exec into it; sessions carry on."""
    a = fx_a(r, b)
    st0 = r.status()
    if not r.dev:
        pv = setup.plugin_version(setup.resolve_root(str(r.home)) or "")
        ev.append("server %s, installed plugin %s" % (st0["version"], pv))
        if not pv:
            raise Failed("cannot read the installed plugin's version")
        if pv != st0["version"]:
            raise Failed("server %s still behind the installed plugin %s" % (st0["version"], pv))
        return "server runs the installed plugin's version %s" % st0["version"]
    new = _bumped(VERSION)
    if not r.next_plugin.exists():
        shutil.copytree(str(PLUGIN_ROOT), str(r.next_plugin),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", ".git"))
    (r.next_plugin / "mailbox" / "VERSION").write_text(new + "\n")
    c = r.start_claude("next", plugin_dir=r.next_plugin, budget=b)
    st1 = wait_until("the server at %s" % new, lambda: (lambda s: s if s and s.get("version") == new else None)(
        client.ping(r.sd)), b, timeout=30)
    ev.append("server %s pid %s -> %s pid %s" % (st0["version"], st0["pid"], st1["version"], st1["pid"]))
    if st1["pid"] != st0["pid"]:
        raise Failed("not re-exec'd in place (pid changed)")
    wait_until("C registered again", lambda: (r.session(c.sid) or {}).get("live"), b, timeout=30)
    wait_until("A registered again", lambda: (r.session(a.sid) or {}).get("live"), b, timeout=30)
    tok = token("okra")
    wait_until("C's stream", lambda: "no message stream" not in _try_send(r, c.name, "Say only: %s" % tok), b,
               timeout=20)
    wait_until("the message at C", lambda: r.messages(c, "mailbox", tok), b, timeout=60)
    r.exactly_once("the message at C", lambda: len(r.messages(c, "mailbox", tok)), ev, b)
    r.close(c)
    return "re-exec'd %s -> %s in place; sessions re-registered and receive" % (st0["version"], new)


def lar_replies(p: "Pane") -> List[str]:
    """Replies Lararium delivered to a Claude (its plugin prompts framed by Lararium)."""
    return [t for t in claude_prompts(p.sid) if "via Lararium" in t.split("\n", 1)[0] and t.startswith("Reply")]


def sc_lararium(r: Run, b: Budget, ev: List[str]) -> str:
    """Side by side with Lararium: while the target runs a mailbox turn, a lar message arrives for it too. Each
    sender gets only its own answer or the merged notice: the mailbox one through the mailbox, the lar one
    through Lararium (A sends both, so both answers come back to A, told apart by their frames)."""
    if not r.lar:
        raise Skip("lar is not installed")
    a, bb = fx_a(r, b), fx_b(r, b)
    r.wait_idle(a, b)
    r.wait_idle(bb, b)
    mt, lt = token("mbx"), token("lar")
    base = len(r.replies(a, bb.name))  # earlier scenarios' replies from B
    long_job = ("Without using any tools, write every integer from 1 to 600 in English words separated by commas, "
                "then on a last line of its own write exactly %s" % mt)
    r.ask_claude_to_send(a, [(bb.name, long_job)])
    wait_until("B in the mailbox turn", lambda: r.messages(bb, a.name, mt) and
               (r.session(bb.sid) or {}).get("activity") == "running", b, timeout=40, every=0.3)
    r.wait_idle(a, b, timeout=30)
    r.ag.prompt(a.agterm_id, 'Call the tool %s exactly once with to="%s" and text="%s". Call no other tool. '
                'Then answer with the single word SENT.' % (LAR_SEND_TOOL, bb.sid, echo(lt)), a.pane)
    wait_until("A's lar send", lambda: any(lt in str(i.get("text")) for i in claude_tool_inputs(a.sid, LAR_SEND_TOOL)),
               b, timeout=30, every=0.5)
    overlap = (r.session(bb.sid) or {}).get("activity") == "running" and len(r.replies(a, bb.name)) == base
    ev.append("lar message sent while B's mailbox turn still ran: %s" % overlap)
    if not overlap:
        raise Failed("no overlap: B's mailbox turn ended before the lar message was sent")
    lar0 = len(lar_replies(a))
    wait_until("the mailbox answer at A", lambda: r.replies(a, bb.name)[base:], b, timeout=90)
    wait_until("the lar answer at A", lambda: lar_replies(a)[lar0:], b, timeout=60)
    time.sleep(max(0.0, min(SETTLE, b.left() - 1)))
    mbx, lar = r.replies(a, bb.name)[base:], lar_replies(a)[lar0:]
    ev.append("mailbox replies at A: %r" % [t[-160:] for t in mbx])
    ev.append("lar replies at A: %r" % [t[:160] for t in lar])
    if len(mbx) != 1:
        raise Failed("%d mailbox replies, expected exactly 1" % len(mbx))
    if lt in mbx[0] or not (mt in mbx[0] or frames.MERGED_NOTICE in mbx[0]):
        raise Failed("the mailbox sender did not get only its own answer or the merged notice: %r" % mbx[0][-200:])
    if any(mt in t for t in lar):
        raise Failed("the lar sender got the mailbox message's answer")
    return "mailbox sender got %s; lar sender got %s" % (
        "the merged notice" if frames.MERGED_NOTICE in mbx[0] else "its own answer",
        "its own answer" if any(lt in t for t in lar) else "Lararium's notice")


SCENARIOS = [
    ("register", sc_register),
    ("doctor-server", sc_doctor_server),
    ("doctor-module", sc_doctor_module),
    ("claude-to-codex", sc_claude_to_codex),
    ("codex-to-claude", sc_codex_to_claude),
    ("claude-to-claude", sc_claude_to_claude),
    ("no-loop", sc_no_loop),
    ("rename", sc_rename),
    ("two-quick", sc_two_quick),
    ("busy-target", sc_busy),
    ("hooked-refused", sc_hooked_refused),
    ("codex-routing", sc_codex_routing),
    ("pair", sc_pair),
    ("cyrillic", sc_cyrillic),
    ("lararium", sc_lararium),
    ("reexec", sc_reexec),
    ("restart", sc_restart),
    ("clear", sc_clear),
]


# ---- driver --------------------------------------------------------------------------------


def run_live(dev: bool, keep: bool, only: Optional[List[str]], out) -> int:
    if os.environ.get("AGTERM_ENABLED") != "1":
        out.write("mailbox selftest --live runs inside agterm (AGTERM_ENABLED is not set)\n")
        return 2
    names = [n for n, _ in SCENARIOS]
    unknown = [n for n in (only or []) if n not in names]
    if unknown:
        out.write("unknown scenario(s): %s; known: %s\n" % (", ".join(unknown), ", ".join(names)))
        return 2
    r = Run(dev, keep, out)
    started = time.strftime("%Y-%m-%dT%H-%M-%S")
    results = []  # (name, status, detail, seconds, evidence)
    out.write("mailbox selftest --live%s (run %s, folders %s)\n" % (" --dev" if dev else "", r.tag, r.base))
    out.flush()
    aborted = None

    def on_signal(signum, frame):
        raise Aborted("signal %d" % signum)

    old = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        if dev:
            r.server_start()
        elif client.ping(r.sd) is None:
            r.server_start()
        for name, fn in SCENARIOS:
            if only and name not in only:
                continue
            ev = []  # type: List[str]
            t0 = time.monotonic()
            budget = Budget(SCENARIO_TIMEOUT)
            try:
                detail = fn(r, budget, ev)
                status = "PASS"
            except Skip as e:
                status, detail = "SKIP", str(e)
            except Failed as e:
                status, detail = "FAIL", str(e)
            except Exception as e:  # noqa: BLE001 - a scenario's bug is its failure, the rest still run
                status, detail = "FAIL", "%s: %s" % (type(e).__name__, e)
                ev.append(traceback.format_exc())
            if status == "FAIL":
                for p in r.panes.values():
                    if p.agterm_id in r.ag.mine:
                        ev.append("screen %s (%s):\n%s" % (p.label, p.name, r.screen(p)))
            secs = time.monotonic() - t0
            results.append((name, status, detail, secs, ev))
            out.write("%-4s %-17s %5.0fs  %s\n" % (status, name, secs, detail))
            out.flush()
    except (KeyboardInterrupt, Aborted) as e:
        aborted = "interrupted" if isinstance(e, KeyboardInterrupt) else "aborted by %s" % e
        out.write("%s; cleaning up\n" % aborted)
    finally:
        for sig in old:  # a second signal must not cut the cleanup short
            signal.signal(sig, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            cleanup(r, keep, dev, out)
        finally:
            for sig, h in old.items():
                signal.signal(sig, h)
            signal.signal(signal.SIGINT, signal.default_int_handler)
    report = write_report(r, started, results, aborted)
    counts = {s: sum(1 for x in results if x[1] == s) for s in ("PASS", "SKIP", "FAIL")}
    out.write("%d pass / %d skip / %d fail%s; report: %s\n" % (
        counts["PASS"], counts["SKIP"], counts["FAIL"], " (%s)" % aborted if aborted else "", report))
    if aborted:
        return 130
    return 1 if counts["FAIL"] else 0


def cleanup(r: Run, keep: bool, dev: bool, out) -> None:
    if keep:
        out.write("kept: workspace %s, MAILBOX_HOME %s\n" % (WORKSPACE, r.sd))
        return
    try:
        r.ag.close_all()
    except Exception as e:  # noqa: BLE001 - still stop the server
        out.write("closing the workspace failed: %s\n" % e)
    if dev:
        try:
            r.server_stop()
        except Exception as e:  # noqa: BLE001
            out.write("stopping the dev server failed: %s\n" % e)


def write_report(r: Run, started: str, results, aborted: Optional[str] = None) -> Path:
    d = r.sd / "selftest"
    d.mkdir(parents=True, exist_ok=True)
    path = d / ("%s.md" % started)
    lines = ["# mailbox selftest --live%s — %s" % (" --dev" if r.dev else "", started), "",
             "mailbox %s; run %s; folders %s; state %s" % (VERSION, r.tag, r.base, r.sd), ""]
    if aborted:
        lines += ["**%s** — only the scenarios below ran." % aborted.capitalize(), ""]
    lines += ["| scenario | result | seconds | detail |", "|---|---|---|---|"]
    for name, status, detail, secs, _ in results:
        lines.append("| %s | %s | %.0f | %s |" % (name, status, secs, detail.replace("|", "\\|")))
    for name, status, detail, secs, ev in results:
        lines += ["", "## %s — %s" % (name, status), "", detail]
        if ev:
            lines += ["", "```"] + [e.replace("```", "'''") for e in ev] + ["```"]
    paths.atomic_write(path, ("\n".join(lines) + "\n").encode("utf-8"))
    return path


def run_unit(out) -> int:
    tests = Path(__file__).resolve().parent.parent / "tests"
    if not tests.is_dir():
        out.write("no unit tests in this copy (%s)\n" % tests)
        return 1
    suite = unittest.defaultTestLoader.discover(str(tests), top_level_dir=str(tests.parent))
    res = unittest.TextTestRunner(stream=out, verbosity=1).run(suite)
    return 0 if res.wasSuccessful() else 1


def configure(p) -> None:
    p.description = ("Run the unit tests; with --live, the regression suite on real Claude Code and Codex "
                     "sessions in an agterm workspace of its own.")
    p.add_argument("--live", action="store_true", help="the live suite (inside agterm)")
    p.add_argument("--dev", action="store_true", help="with --live: this checkout, nothing installed used")
    p.add_argument("--keep", action="store_true", help="with --live: leave the workspace and sessions open")
    p.add_argument("--only", default="", help="with --live: comma-separated scenario names")


def cmd_selftest(ns, out) -> int:
    if not ns.live:
        return run_unit(out)
    only = [s.strip() for s in ns.only.split(",") if s.strip()] or None
    return run_live(ns.dev, ns.keep, only, out)
