"""Install and check: the `~/.local/bin/mailbox` wrapper, Codex config (MCP server + hooks), the `local.mailbox`
LaunchAgent, `setup claude-code` and `doctor`.

Every function takes the home folder (and other places) as arguments, so tests run on temp homes only.
"""
import inspect
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections import namedtuple
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import VERSION, client, paths

PLUGIN_KEY = "bos@beware-of-skills"
MODULE_ENTRY = "../mailbox/module/register.js"
LABEL = "local.mailbox"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")
HOOK_TIMEOUT = 5
PYTHON = "/usr/bin/python3"
WRAPPER_MARK = "# mailbox wrapper, written by `mailbox setup`"
OUR_TABLE = ("mcp_servers", "mailbox")
_OUR_HOOK = re.compile(r"(^|[/'\"\s])mailbox'? hook codex (%s)$" % "|".join(HOOK_EVENTS))

Check = namedtuple("Check", "name ok detail")


class SetupError(Exception):
    pass


def home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def wrapper_path(home: Path) -> Path:
    return Path(home) / ".local" / "bin" / "mailbox"


def default_codex_home(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"))


def plist_path(home: Path) -> Path:
    return Path(home) / "Library" / "LaunchAgents" / (LABEL + ".plist")


# ---- the wrapper ----------------------------------------------------------------


def resolve_root(home):
    """The active bos plugin root (holding bin/mailbox): $MAILBOX_ROOT, else the installPath of bos in
    ~/.claude/plugins/installed_plugins.json, else the most recently modified cache copy, else the checkout
    ~/pets/beware-of-skills/plugins/bos; None if there is none. Copied verbatim into the wrapper: stdlib only."""
    import json as _json
    import os as _os

    def has_bin(r):
        return bool(r) and _os.path.isfile(_os.path.join(r, "bin", "mailbox"))

    env = _os.environ.get("MAILBOX_ROOT")
    if has_bin(env):
        return env
    try:
        with open(_os.path.join(home, ".claude", "plugins", "installed_plugins.json")) as f:
            entries = _json.load(f).get("plugins", {}).get("bos@beware-of-skills") or []
        entries = [e for e in entries if isinstance(e, dict)]
        entries.sort(key=lambda e: (e.get("scope", "user") == "user", str(e.get("lastUpdated") or "")), reverse=True)
        for e in entries:
            if has_bin(e.get("installPath")):
                return e["installPath"]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    cache = _os.path.join(home, ".claude", "plugins", "cache", "beware-of-skills", "bos")
    try:
        dirs = [_os.path.join(cache, n) for n in _os.listdir(cache)]
    except OSError:
        dirs = []
    dirs = [d for d in dirs if has_bin(d)]
    if dirs:
        return max(dirs, key=_os.path.getmtime)
    checkout = _os.path.join(home, "pets", "beware-of-skills", "plugins", "bos")
    return checkout if has_bin(checkout) else None


_WRAPPER = '''#!/usr/bin/python3
{mark}: runs bin/mailbox of the active bos plugin.
# The LaunchAgent and Codex point here, never at a plugin cache path, so a plugin update needs no rewrite.
import os
import sys

PYTHON = {python!r}


{resolve}

def main():
    args = sys.argv[1:]
    root = resolve_root(os.path.expanduser("~"))
    if root is not None:
        try:
            os.execv(PYTHON, [PYTHON, os.path.join(root, "bin", "mailbox")] + args)
        except OSError as e:
            sys.stderr.write("mailbox: cannot run %s: %s\\n" % (root, e))
    else:
        sys.stderr.write("mailbox: no bos plugin found; install it: claude plugin install {key}\\n")
    return 0 if args[:1] == ["hook"] else 1  # a hook never blocks Codex


if __name__ == "__main__":
    sys.exit(main())
'''


def wrapper_source() -> str:
    return _WRAPPER.format(
        mark=WRAPPER_MARK, python=PYTHON, resolve=inspect.getsource(resolve_root), key=PLUGIN_KEY
    )


def _is_ours(path: Path) -> bool:
    if path.is_symlink():
        return os.path.basename(os.readlink(str(path))) == "mailbox"
    try:
        return WRAPPER_MARK in path.read_text(errors="replace")[:500]
    except OSError:
        return False


def install_wrapper(bin_dir: Path) -> Path:
    """Write the wrapper as bin_dir/mailbox (0755); replaces an earlier wrapper or symlink, refuses anything else."""
    path = Path(bin_dir) / "mailbox"
    if (path.exists() or path.is_symlink()) and not _is_ours(path):
        raise SetupError("%s exists and is not the mailbox wrapper; move it away first" % path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = wrapper_source()
    if not path.is_symlink() and path.exists() and path.read_text(errors="replace") == data:
        return path
    if path.is_symlink():
        path.unlink()
    _write(path, data, 0o755)
    return path


def remove_wrapper(bin_dir: Path) -> bool:
    path = Path(bin_dir) / "mailbox"
    if (path.exists() or path.is_symlink()) and _is_ours(path):
        path.unlink()
        return True
    return False


# ---- file writes ------------------------------------------------------------------


def _write(path: Path, text, mode: Optional[int] = None) -> None:
    """Replace the file's content atomically, through a symlink, keeping its mode (or `mode` for a new file)."""
    real = Path(os.path.realpath(str(path)))
    data = text.encode("utf-8") if isinstance(text, str) else text
    if mode is None:
        try:
            mode = os.stat(str(real)).st_mode & 0o7777
        except OSError:
            mode = 0o600
    real.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + real.name + ".", suffix=".tmp", dir=str(real.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(real))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read(path: Path) -> Optional[bytes]:
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


# ---- Codex config.toml (text edit) ---------------------------------------------------

_HEADER = re.compile(r"^\s*\[\[?\s*(.+?)\s*\]\]?\s*(#.*)?$")
_KEY_PART = re.compile(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'|([A-Za-z0-9_-]+)')


def _table_name(line: str) -> Optional[Tuple[str, ...]]:
    m = _HEADER.match(line)
    if not m:
        return None
    parts = []
    for p in re.split(r"\s*\.\s*(?=(?:[^\"']|\"[^\"]*\"|'[^']*')*$)", m.group(1)):
        k = _KEY_PART.fullmatch(p.strip())
        if not k:
            return None
        parts.append(next(g for g in k.groups() if g is not None))
    return tuple(parts)


def _our_spans(lines: List[str]) -> List[Tuple[int, int]]:
    """[start, end) line spans of our table and its sub-tables, each without trailing blank/comment lines."""
    spans, start = [], None
    for i, line in enumerate(lines + ["[]"]):
        name = _table_name(line) if i < len(lines) else ()
        if name is None:
            continue
        ours = name[:2] == OUR_TABLE
        if start is not None and not ours:
            end = i
            while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
                end -= 1
            spans.append((start, end))
            start = None
        if ours and start is None:
            start = i
    return spans


def mcp_block(wrapper) -> List[str]:
    return [
        "[mcp_servers.mailbox]",
        "command = %s" % json.dumps(str(wrapper)),
        'args = ["mcp"]',
        'default_tools_approval_mode = "approve"',
    ]


def edit_config(text: str, wrapper, remove: bool) -> str:
    """config.toml with our [mcp_servers.mailbox] added (in place of an earlier one) or removed; rest kept."""
    lines = text.split("\n") if text else []
    trailing_nl = text.endswith("\n")
    if trailing_nl:
        lines = lines[:-1]
    spans = _our_spans(lines)
    block = [] if remove else mcp_block(wrapper)
    if spans:
        first = spans[0][0]
        for s, e in reversed(spans):
            del lines[s:e]
            # a blank line left on both sides of the cut: keep one
            if s < len(lines) and not lines[s].strip() and (s == 0 or not lines[s - 1].strip()):
                del lines[s]
        lines[first:first] = block + ([""] if block and first < len(lines) and lines[first].strip() else [])
        if not block and first == len(lines) and lines and not lines[-1].strip():
            lines.pop()  # we were the last table: drop the blank line that separated us
    elif block:
        if lines and lines[-1].strip():
            lines.append("")
        lines += block
    if not lines:
        return ""
    return "\n".join(lines) + ("\n" if trailing_nl or block else "")


def hook_command(wrapper, event: str) -> str:
    return "%s hook codex %s" % (shlex.quote(str(wrapper)), event)


def _hook_group_ours(group) -> bool:
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return bool(hooks) and all(
        isinstance(h, dict) and isinstance(h.get("command"), str) and _OUR_HOOK.search(h["command"]) for h in hooks
    )


def edit_hooks(data: dict, wrapper, remove: bool) -> dict:
    """hooks.json with our four entries appended (or replaced where they are) or removed; others untouched."""
    hooks = data.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        groups = hooks.get(event) or []
        ours = [i for i, g in enumerate(groups) if _hook_group_ours(g)]
        mine = {"hooks": [{"type": "command", "command": hook_command(wrapper, event), "timeout": HOOK_TIMEOUT}]}
        if remove:
            groups = [g for i, g in enumerate(groups) if i not in ours]
        elif ours:
            groups = [mine if i == ours[0] else g for i, g in enumerate(groups) if i == ours[0] or i not in ours]
        else:
            groups = list(groups) + [mine]
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    return data


def run_codex_list(codex_home: Path) -> Tuple[int, str, str]:
    """`codex mcp list --json` against CODEX_HOME=codex_home (raises FileNotFoundError without codex)."""
    env = dict(os.environ, CODEX_HOME=str(codex_home))
    env.pop("CODEX_CONTROL_SOCKET", None)
    r = subprocess.run(
        ["codex", "mcp", "list", "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def _codex_servers(codex_home: Path, run: Callable) -> List[dict]:
    try:
        rc, out, err = run(codex_home)
    except FileNotFoundError:
        raise SetupError("codex not found on PATH; it is needed to check the config")
    except (OSError, subprocess.SubprocessError) as e:
        raise SetupError("codex mcp list failed: %s" % e)
    if rc != 0:
        raise SetupError("codex cannot load %s: %s" % (codex_home / "config.toml", _first_error(err)))
    try:
        servers = json.loads(out or "[]")
    except ValueError:
        raise SetupError("codex mcp list --json answered something that is not JSON")
    return servers if isinstance(servers, list) else []


def _first_error(err: str) -> str:
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    return " / ".join(lines[:4]) or "exit status non-zero"


def setup_codex(codex_home: Path, remove: bool, home: Optional[Path] = None, run: Callable = run_codex_list) -> List[str]:
    """Add (or with remove, take out) our MCP server in config.toml and our hooks in hooks.json; validated by
    `codex mcp list`, both files restored if Codex then fails to load them."""
    home = Path(home) if home is not None else home_dir()
    codex_home = Path(codex_home)
    wrapper = wrapper_path(home)
    cfg, hk = codex_home / "config.toml", codex_home / "hooks.json"
    old_cfg, old_hk = _read(cfg), _read(hk)
    if old_cfg is not None:
        _codex_servers(codex_home, run)  # refuse a file Codex cannot load before touching it
    try:
        hooks_data = json.loads(old_hk.decode("utf-8")) if old_hk is not None else {}
    except ValueError as e:
        raise SetupError("%s is not valid JSON (%s); fix it first" % (hk, e))
    if not isinstance(hooks_data, dict) or not isinstance(hooks_data.get("hooks", {}), dict):
        raise SetupError("%s is not an object with a \"hooks\" object; fix it first" % hk)
    if any(not isinstance(v, list) for v in hooks_data.get("hooks", {}).values()):
        raise SetupError("%s has a hook event that is not a list; fix it first" % hk)

    new_cfg = edit_config((old_cfg or b"").decode("utf-8"), wrapper, remove)
    new_hk = json.dumps(edit_hooks(hooks_data, wrapper, remove), indent=2, ensure_ascii=False) + "\n"
    changed = []
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if new_cfg.encode("utf-8") != (old_cfg or b""):
            _write(cfg, new_cfg)
            changed.append(cfg)
        if old_hk is None and remove:
            pass
        elif old_hk is None or json.loads(old_hk.decode("utf-8")) != json.loads(new_hk):
            _write(hk, new_hk)
            changed.append(hk)
        servers = _codex_servers(codex_home, run)
        ours = [s for s in servers if isinstance(s, dict) and s.get("name") == "mailbox"]
        if remove and ours:
            raise SetupError("codex still lists a mailbox MCP server after the edit")
        if not remove:
            t = (ours[0].get("transport") or {}) if ours else {}
            if t.get("command") != str(wrapper) or t.get("args") != ["mcp"]:
                raise SetupError("codex does not list the mailbox MCP server as written")
    except BaseException as e:
        for path, old in ((cfg, old_cfg), (hk, old_hk)):
            if path not in changed:
                continue
            if old is None:
                os.unlink(str(path))
            else:
                _write(path, old)
        if isinstance(e, SetupError):
            raise SetupError("%s; %s restored" % (e, ", ".join(str(p) for p in changed) or "nothing changed"))
        raise
    verb = "removed from" if remove else "set in"
    msgs = ["mailbox MCP server %s %s" % (verb, cfg), "mailbox hooks %s %s" % (verb, hk)]
    if not remove:
        msgs.append("Codex may ask to trust the new hooks once (/hooks); start a new Codex session to pick them up")
    return msgs


def codex_configured(codex_home: Path, wrapper) -> Tuple[bool, bool]:
    """(our MCP table points at the wrapper, all four hooks are there), read from the files only."""
    try:
        text = (Path(codex_home) / "config.toml").read_text()
    except OSError:
        text = ""
    lines = text.split("\n")
    mcp_ok = any(
        "command = %s" % json.dumps(str(wrapper)) in lines[s:e] and 'args = ["mcp"]' in lines[s:e]
        for s, e in _our_spans(lines)
    )
    data = paths.read_json(Path(codex_home) / "hooks.json", {})
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    hooks_ok = isinstance(hooks, dict) and all(
        any(_hook_group_ours(g) for g in (hooks.get(ev) or []) if isinstance(g, dict)) for ev in HOOK_EVENTS
    )
    return mcp_ok, hooks_ok


# ---- launchd ------------------------------------------------------------------------


def run_launchctl(*args) -> Tuple[int, str, str]:
    r = subprocess.run(["launchctl"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def plist_dict(wrapper, state_dir: Optional[Path]) -> dict:
    d = {
        "Label": LABEL,
        "ProgramArguments": [str(wrapper), "daemon"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Background",
    }
    if state_dir is not None:
        d["EnvironmentVariables"] = {"MAILBOX_HOME": str(state_dir)}
        d["StandardErrorPath"] = str(Path(state_dir) / "launchd.log")
    return d


def autostart_loaded(launchctl: Callable = None, uid: Optional[int] = None) -> bool:
    launchctl = launchctl or run_launchctl
    uid = os.getuid() if uid is None else uid
    try:
        return launchctl("print", "gui/%d/%s" % (uid, LABEL))[0] == 0
    except (OSError, subprocess.SubprocessError):
        return False


def autostart(
    on: bool,
    home: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    launchctl: Callable = None,
    uid: Optional[int] = None,
) -> List[str]:
    """`mailbox autostart on|off`: the LaunchAgent local.mailbox runs `<wrapper> daemon` at login and again
    after a crash (KeepAlive unless it exits cleanly)."""
    launchctl = launchctl or run_launchctl
    home = Path(home) if home is not None else home_dir()
    uid = os.getuid() if uid is None else uid
    plist = plist_path(home)
    target = "gui/%d/%s" % (uid, LABEL)
    if not on:
        launchctl("bootout", target)  # not loaded is fine
        if plist.exists():
            plist.unlink()
        return ["autostart off (%s removed)" % plist]
    msgs = []
    wrapper = wrapper_path(home)
    if not _is_ours(wrapper) or not wrapper.exists():
        install_wrapper(wrapper.parent)
        msgs.append("installed %s" % wrapper)
    explicit = state_dir is not None or bool(os.environ.get("MAILBOX_HOME"))
    sd = Path(state_dir) if state_dir is not None else paths.state_dir()
    sd.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = plistlib.dumps(plist_dict(wrapper, sd if explicit else None))
    _write(plist, data, 0o644)
    launchctl("bootout", target)
    # a server started on first use holds the lock: stop it so the LaunchAgent's own server takes over
    if client.ping(sd) is not None:
        try:
            client.call("POST", "/shutdown", {}, state_dir=sd)
        except client.ClientError:
            pass
        for _ in range(100):
            if client.ping(sd, timeout=0.2) is None:
                break
            time.sleep(0.05)
    rc, out, err = launchctl("bootstrap", "gui/%d" % uid, str(plist))
    if rc != 0:
        raise SetupError("launchctl bootstrap failed: %s" % _first_error(err or out))
    msgs.append("autostart on (%s loaded)" % plist)
    return msgs


# ---- Claude Code and doctor ------------------------------------------------------------


def _plugin_module_listed(root: str) -> Tuple[bool, str]:
    hooks = paths.read_json(Path(root) / "hooks" / "hooks.json", None)
    mods = hooks.get("modules") if isinstance(hooks, dict) else None
    if not isinstance(mods, list) or MODULE_ENTRY not in mods:
        return False, "%s does not list the mailbox module %s" % (Path(root) / "hooks" / "hooks.json", MODULE_ENTRY)
    js = (Path(root) / "hooks" / MODULE_ENTRY).resolve()
    if not js.is_file():
        return False, "the mailbox module %s is missing" % js
    return True, "module listed in %s" % (Path(root) / "hooks" / "hooks.json")


def plugin_version(root: str) -> Optional[str]:
    try:
        return (Path(root) / "mailbox" / "VERSION").read_text().strip() or None
    except OSError:
        return None


def setup_claude_code(home: Optional[Path] = None) -> Tuple[bool, List[str]]:
    """Nothing to write: the module ships in bos. Checks bos is installed and lists the module."""
    home = Path(home) if home is not None else home_dir()
    root = resolve_root(str(home))
    if root is None:
        return False, ["the bos plugin is not installed; run: claude plugin install %s" % PLUGIN_KEY]
    ok, detail = _plugin_module_listed(root)
    lines = ["bos plugin at %s" % root, detail]
    if not ok:
        lines.append("update the plugin: claude plugin update %s (then restart Claude Code)" % PLUGIN_KEY)
        return False, lines
    v = plugin_version(root)
    if v != VERSION:
        lines.append("installed plugin is mailbox %s, this copy is %s" % (v, VERSION))
    lines.append("Claude Code sessions started from now on register with the mailbox")
    return True, lines


def doctor(
    home: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    codex_home: Optional[Path] = None,
    launchctl: Callable = None,
    path: Optional[str] = None,
    uid: Optional[int] = None,
) -> List[Check]:
    home = Path(home) if home is not None else home_dir()
    sd = Path(state_dir) if state_dir is not None else paths.state_dir()
    cx = Path(codex_home) if codex_home is not None else default_codex_home()
    path = os.environ.get("PATH", "") if path is None else path
    wrapper = wrapper_path(home)
    checks = []

    found = shutil.which("mailbox", path=path)
    if not wrapper.exists() or not _is_ours(wrapper):
        checks.append(Check("wrapper", False, "%s missing; run: mailbox setup" % wrapper))
    elif found is None or os.path.realpath(found) != os.path.realpath(str(wrapper)):
        checks.append(Check("wrapper", False, "%s is not what PATH finds (%s); add %s to PATH" % (
            wrapper, found or "nothing", wrapper.parent)))
    else:
        checks.append(Check("wrapper", True, str(wrapper)))

    root = resolve_root(str(home))
    if root is None:
        checks.append(Check("plugin", False, "bos not installed; run: claude plugin install %s" % PLUGIN_KEY))
    else:
        ok, detail = _plugin_module_listed(root)
        checks.append(Check("plugin", ok, detail))

    st = client.ping(sd)
    if st is None:
        checks.append(Check("server", False, "not running (state %s); run: mailbox daemon --detach" % sd))
        checks.append(Check("version", False, "server not running"))
    else:
        checks.append(Check("server", True, "pid %s, version %s" % (st.get("pid"), st.get("version"))))
        pv = plugin_version(root) if root else None
        versions = {"server": st.get("version"), "this mailbox": VERSION}
        if pv:
            versions["installed plugin"] = pv
        detail = ", ".join("%s %s" % kv for kv in versions.items())
        if len(set(versions.values())) == 1:
            checks.append(Check("version", True, detail))
        else:
            checks.append(Check("version", False, detail + " (a newer Claude session re-execs it; or: mailbox daemon stop)"))

    plist = plist_path(home)
    if not plist.exists():
        checks.append(Check("autostart", False, "%s missing; run: mailbox autostart on" % plist))
    elif not autostart_loaded(launchctl, uid):
        checks.append(Check("autostart", False, "%s not loaded; run: mailbox autostart on" % LABEL))
    else:
        checks.append(Check("autostart", True, "%s loaded" % LABEL))

    cs = (st or {}).get("codex") if st else None
    if st is None:
        checks.append(Check("codex daemon", False, "server not running"))
    elif not isinstance(cs, dict):
        checks.append(Check("codex daemon", False, "server does not report the Codex adapter"))
    elif cs.get("connected"):
        checks.append(Check("codex daemon", True, "followed at %s (%s threads)" % (cs.get("socket"), cs.get("followed"))))
    else:
        checks.append(Check("codex daemon", False, "not connected to %s (is `codex app-server daemon` running?)"
                            % cs.get("socket")))

    mcp_ok, hooks_ok = codex_configured(cx, wrapper)
    checks.append(Check("codex mcp", mcp_ok, ("[mcp_servers.mailbox] in %s" if mcp_ok else
                                              "no [mcp_servers.mailbox] for %s in %%s; run: mailbox setup codex" % wrapper)
                        % (cx / "config.toml")))
    checks.append(Check("codex hooks", hooks_ok, ("our 4 hooks in %s" if hooks_ok else
                                                  "our hooks missing in %s; run: mailbox setup codex")
                        % (cx / "hooks.json")))
    return checks


# ---- CLI -------------------------------------------------------------------------------


def configure_setup(p) -> None:
    p.description = "Install the ~/.local/bin/mailbox wrapper (no target), or set up Claude Code / Codex."
    p.add_argument("target", nargs="?", choices=["claude-code", "codex"])
    p.add_argument("--remove", action="store_true")


def cmd_setup(ns, out) -> int:
    home = home_dir()
    bin_dir = wrapper_path(home).parent
    if ns.target is None:
        if ns.remove:
            out.write(("removed %s\n" if remove_wrapper(bin_dir) else "no wrapper at %s\n") % wrapper_path(home))
            return 0
        w = install_wrapper(bin_dir)
        out.write("installed %s\n" % w)
        if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
            out.write("add %s to PATH\n" % bin_dir)
        return 0
    if ns.target == "claude-code":
        ok, lines = setup_claude_code(home)
        out.write("".join(l + "\n" for l in lines))
        return 0 if ok else 1
    if not ns.remove and not wrapper_path(home).exists():
        out.write("installed %s\n" % install_wrapper(bin_dir))
    try:
        msgs = setup_codex(default_codex_home(), ns.remove, home=home)
    except SetupError as e:
        raise _cli_error(e)
    out.write("".join(m + "\n" for m in msgs))
    return 0


def configure_autostart(p) -> None:
    p.description = "Start the mailbox server at login (LaunchAgent %s)." % LABEL
    p.add_argument("state", choices=["on", "off"])


def cmd_autostart(ns, out) -> int:
    try:
        msgs = autostart(ns.state == "on", state_dir=ns.state_dir, launchctl=run_launchctl)
    except SetupError as e:
        raise _cli_error(e)
    out.write("".join(m + "\n" for m in msgs))
    return 0


def configure_doctor(p) -> None:
    p.description = "Check the install: wrapper, plugin, server, version, autostart, Codex."


def cmd_doctor(ns, out) -> int:
    checks = doctor(state_dir=ns.state_dir, launchctl=run_launchctl)
    w = max(len(c.name) for c in checks)
    for c in checks:
        out.write("%s %s  %s\n" % ("ok  " if c.ok else "FAIL", c.name.ljust(w), c.detail))
    return 0 if all(c.ok for c in checks) else 1


def _cli_error(e: Exception) -> Exception:
    return client.ClientError(str(e))
