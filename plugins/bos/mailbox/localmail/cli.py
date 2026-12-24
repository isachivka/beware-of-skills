"""The `mailbox` command. Exit codes: 0 ok, 1 user error (message on stderr), 2 usage."""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Dict, List

from . import VERSION, client, paths, server
from .client import ClientError

AUTOSTART_LABEL = "local.mailbox"  # setup.LABEL; launchd sets XPC_SERVICE_NAME to it


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def _table(rows: List[List[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)


def _parse_kv(items: List[str]) -> Dict[str, str]:
    out = {}
    for it in items:
        k, sep, v = it.partition("=")
        if not sep or not k:
            raise UsageError("expected key=value, got %r" % it)
        out[k] = v
    return out


def _fmt_tags(tags: Dict[str, str]) -> str:
    return ",".join("%s=%s" % kv for kv in sorted(tags.items()))


# ---- subcommands (handler(ns, out) -> exit code) ----------------------------------


def cmd_ls(ns, out) -> int:
    want = _parse_kv(ns.tag)
    client.ensure_running(ns.state_dir)
    sessions = client.call("GET", "/sessions", state_dir=ns.state_dir)["sessions"]
    sessions = [s for s in sessions if all(s.get("tags", {}).get(k) == v for k, v in want.items())]
    rows = [["NAME", "HARNESS", "ACTIVITY"] + (["FOLDER", "TITLE", "TAGS", "ALSO"] if ns.long else [])]
    for s in sessions:
        row = [s["name"], s["harness"], s["activity"] if s.get("live", True) else "offline"]
        if ns.long:
            row += [s.get("cwd") or "", s.get("title") or "", _fmt_tags(s.get("tags", {})), s.get("given") or ""]
        rows.append(row)
    out.write(_table(rows) + "\n")
    return 0


def cmd_send(ns, out) -> int:
    client.ensure_running(ns.state_dir)
    body = {"to": ns.name, "text": " ".join(ns.text)}
    if ns.now:
        body["now"] = True
    r = client.call("POST", "/send", body, state_dir=ns.state_dir)
    out.write("queued for %s (%s)\n" % (ns.name, r["message_id"]))
    if r.get("note"):
        out.write(r["note"] + "\n")
    return 0


def cmd_name(ns, out) -> int:
    client.ensure_running(ns.state_dir)
    r = client.call("POST", "/name", {"ref": ns.ref, "name": ns.new}, state_dir=ns.state_dir)
    if r.get("also"):
        out.write("shown as %s (its agterm tab names it); %s reaches it too\n" % (r["name"], r["also"]))
    else:
        out.write("named %s\n" % r["name"])
    return 0


def cmd_tag(ns, out) -> int:
    tags = _parse_kv(ns.pairs)
    client.ensure_running(ns.state_dir)
    r = client.call("POST", "/tag", {"ref": ns.ref, "tags": tags}, state_dir=ns.state_dir)
    out.write("%s: %s\n" % (r["name"], _fmt_tags(r["tags"]) or "-"))
    return 0


def cmd_status(ns, out) -> int:
    st = client.ensure_running(ns.state_dir)
    out.write(
        "pid: %s\nversion: %s\nprotocol: %s\nport: %s\nsessions: %s\n"
        % (st["pid"], st["version"], st["protocol"], st["port"], st["sessions"])
    )
    return 0


def cmd_daemon(ns, out) -> int:
    sd = ns.state_dir if ns.state_dir is not None else paths.state_dir()
    if ns.log:
        log = Path(sd) / "daemon.log"
        try:
            out.write(log.read_text())
        except OSError:
            raise ClientError("no log at %s" % log)
        return 0
    if ns.action == "stop":
        if client.ping(sd) is None:
            out.write("mailbox server is not running\n")
        else:
            client.call("POST", "/shutdown", {}, state_dir=sd)
            out.write("stopped\n")
        return 0
    if ns.detach:
        out.write("mailbox server running (pid %d)\n" % server.detach(sd))
        return 0
    # launchd's instance owns the server: one a client started while launchd restarted it is replaced,
    # otherwise this one exits 0 and launchd (KeepAlive on failure only) stops running it
    return server.run(sd, log=True, takeover=os.environ.get("XPC_SERVICE_NAME") == AUTOSTART_LABEL)


def cmd_stream(ns, out) -> int:
    client.ensure_running(ns.state_dir)
    for item in client.stream(ns.id, ns.load, state_dir=ns.state_dir):
        out.write(json.dumps(item) + "\n")
        out.flush()
    return 0


# Extension point: Tasks 9-11 add `mcp`, `hook codex`, `setup`, `autostart`, `doctor`, `selftest`
# with register(name, configure(subparser), handler(ns, out) -> int) before main() runs.
_extra = []  # type: List[tuple]


def register(name: str, configure: Callable, handler: Callable) -> None:
    _extra.append((name, configure, handler))


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="mailbox", description="Same-machine mailbox between agent sessions.")
    p.add_argument("--version", action="store_true")
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)

    s = sub.add_parser("ls", help="list sessions")
    s.add_argument("-l", "--long", action="store_true")
    s.add_argument("--tag", action="append", default=[], metavar="k=v")
    s.set_defaults(fn=cmd_ls)

    s = sub.add_parser("send", help="send a message to a session")
    s.add_argument("name")
    s.add_argument("text", nargs="+")
    s.add_argument("--now", action="store_true")
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("name", help="rename a session")
    s.add_argument("ref")
    s.add_argument("new")
    s.set_defaults(fn=cmd_name)

    s = sub.add_parser("tag", help="set tags on a session")
    s.add_argument("ref")
    s.add_argument("pairs", nargs="+", metavar="k=v")
    s.set_defaults(fn=cmd_tag)

    s = sub.add_parser("status", help="show the server")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("daemon", help="run the server (foreground by default)")
    s.add_argument("action", nargs="?", choices=["stop"])
    s.add_argument("--detach", action="store_true")
    s.add_argument("--log", action="store_true")
    s.set_defaults(fn=cmd_daemon)

    s = sub.add_parser("stream", help="print the NDJSON message stream of a session")
    s.add_argument("id")
    s.add_argument("--load", required=True)
    s.set_defaults(fn=cmd_stream)

    for name, configure, handler in _extra:
        sp = sub.add_parser(name)
        configure(sp)
        sp.set_defaults(fn=handler)
    return p


def main(argv=None, out=None, err=None, state_dir=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    out = out or sys.stdout
    err = err or sys.stderr
    if argv[:1] == ["hook"]:
        return _hook.main(argv[1:], state_dir=state_dir)  # never argparse: any command line exits 0
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
        if ns.version:
            out.write("mailbox %s\n" % VERSION)
            return 0
        if not getattr(ns, "fn", None):
            raise UsageError("a command is required")
        ns.state_dir = state_dir
        return ns.fn(ns, out)
    except UsageError as e:
        err.write("mailbox: %s\n%s" % (e, parser.format_usage()))
        return 2
    except SystemExit as e:  # --help
        return e.code if isinstance(e.code, int) else 0
    except (ClientError, server.ServerError) as e:
        err.write("mailbox: %s\n" % e)
        return 1
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130


# Imported last: these modules import cli's neighbours (client, server) and register into _extra.
from . import hook as _hook, mcp as _mcp, selftest as _selftest, setup as _setup  # noqa: E402


def _configure_hook(p) -> None:
    p.description = "Codex hook: register an in-terminal Codex (reads the hook JSON on stdin; always exits 0)."
    p.add_argument("args", nargs=argparse.REMAINDER, help="codex <event>")


register("mcp", _mcp.configure, _mcp.cmd_mcp)
register("hook", _configure_hook, lambda ns, out: _hook.main(ns.args, state_dir=ns.state_dir))
register("setup", _setup.configure_setup, _setup.cmd_setup)
register("autostart", _setup.configure_autostart, _setup.cmd_autostart)
register("doctor", _setup.configure_doctor, _setup.cmd_doctor)
register("selftest", _selftest.configure, _selftest.cmd_selftest)
