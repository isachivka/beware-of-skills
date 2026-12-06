#!/usr/bin/env python3
"""Forked sessions (agterm-fork: `claude --resume <parent> --fork-session`).

A fork's argv names its PARENT, and a fork that never got a prompt has a session id but
no transcript: claude writes it on the first message. Restore used to skip such a pane
("transcript gone from disk") and archive typed `--resume <fork id>`, which finds no
conversation. The hook now records the parent as `fork_of`, and an unused fork is
forked from its parent again."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = "11111111-1111-4111-8111-111111111111"
FORK = "22222222-2222-4222-8222-222222222222"
PANE = "AAAAAAAA-0000-0000-0000-000000000001"


def load(name, fname):
    tmp = os.path.join(tempfile.mkdtemp(), name + ".py")
    shutil.copy(os.path.join(HERE, fname), tmp)
    spec = importlib.util.spec_from_file_location(name, tmp)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


m = load("agterm_backup_fork", "agterm-backup")
c = load("capture_fork", "capture.py")

FORK_ARGV = ["claude", "--dangerously-skip-permissions", "--resume", PARENT, "--fork-session"]


def test_fork_parent():
    assert m.fork_parent(FORK_ARGV[1:]) == PARENT
    assert m.fork_parent(["--resume=" + PARENT, "--fork-session"]) == PARENT
    assert m.fork_parent(["--resume", PARENT]) is None            # a plain resume
    assert m.fork_parent(["fork", PARENT], "codex") == PARENT
    assert m.fork_parent(["resume", PARENT], "codex") is None
    assert c.fork_parent(FORK_ARGV[1:], "claude") == PARENT


def test_capture_records_parent_on_the_fork_event():
    assert c.fork_of(FORK_ARGV, "claude", "fork", FORK, {}) == PARENT
    # same session later on (Stop, no argv read): carried over
    assert c.fork_of([], "claude", "Stop", FORK,
                     {"claude_session_id": FORK, "fork_of": PARENT}) == PARENT
    # /clear in the fork's pane: a session of its own, though the argv is unchanged
    assert c.fork_of(FORK_ARGV, "claude", "clear", "33333333-3333-4333-8333-333333333333",
                     {"claude_session_id": FORK, "fork_of": PARENT}) is None
    assert c.fork_of(["claude", "--resume", PARENT], "claude", "resume", PARENT, {}) is None


def test_resume_cmd_fork():
    assert m.resume_cmd("claude", PARENT, ["--model", "opus"], fork=True) == \
        "claude --resume %s --fork-session --model opus" % PARENT
    assert m.resume_cmd("codex", PARENT, [], fork=True) == "codex fork %s" % PARENT


def _restore_plan(record, transcripts, snapshot=None):
    root = tempfile.mkdtemp()
    live = os.path.join(root, "live")
    projects = os.path.join(root, "projects", "-proj")
    os.makedirs(live)
    os.makedirs(projects)
    for sid in transcripts:
        open(os.path.join(projects, sid + ".jsonl"), "w").close()
    record = dict(record, transcript_path=os.path.join(projects, record["claude_session_id"]
                                                         + ".jsonl"))
    with open(os.path.join(live, PANE + "-left.json"), "w") as fh:
        json.dump(record, fh)
    m.LIVE_DIR = live
    m.PROJECTS = os.path.dirname(projects)
    m.LATEST = os.path.join(root, "snapshot.json")
    if snapshot:
        with open(m.LATEST, "w") as fh:
            json.dump(snapshot, fh)
    m.agterm_launch_ts = lambda: None
    m.load_tree = lambda: {"workspaces": [{"name": "W", "sessions": [
        {"id": PANE, "cwd": "/proj", "foreground": ["-zsh"]}]}]}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        m.cmd_restore(types.SimpleNamespace(as_of=None, dry_run=True, from_live=False))
    return out.getvalue()


BASE = {"agent": "claude", "pane_uuid": PANE, "pane_role": "left",
        "claude_session_id": FORK, "resume_flags": ["--dangerously-skip-permissions"],
        "source": "fork", "ts": "2026-12-06T09:18:34Z", "cwd": "/proj"}


def test_restore_unused_fork_forks_the_parent_again():
    out = _restore_plan(dict(BASE, fork_of=PARENT), [PARENT])
    assert ("claude --resume %s --fork-session --dangerously-skip-permissions" % PARENT) in out
    assert "SKIP" not in out


def test_restore_used_fork_resumes_itself():
    out = _restore_plan(dict(BASE, fork_of=PARENT), [PARENT, FORK])
    assert "claude --resume %s --dangerously-skip-permissions" % FORK in out
    assert "--fork-session" not in out


def test_restore_unused_fork_from_before_the_hook_knew_the_parent():
    snap = {"ts": "2026-12-06T09:30:00Z", "panes": [{
        "pane_uuid": PANE, "pane_role": "left", "agent": "claude",
        "claude_session_id": FORK, "fork_of": PARENT, "resume_flags": []}]}
    out = _restore_plan(BASE, [PARENT], snapshot=snap)
    assert "claude --resume %s --fork-session" % PARENT in out


def test_restore_without_parent_still_skips():
    out = _restore_plan(BASE, [])
    assert "SKIP: transcript gone from disk" in out


def main():
    failed = 0
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print("FAIL %s %s" % (name, exc))
    print("%d passed, %d failed" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
