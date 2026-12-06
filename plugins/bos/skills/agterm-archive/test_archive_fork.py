#!/usr/bin/env python3
"""agterm-archive and forked sessions (agterm-fork: `claude --resume <parent>
--fork-session`).

Two ways a fork came back wrong: with no hook record the id was read off the argv —
the PARENT's, so the restored pane joined the parent's session; and an unused fork
(never prompted, so no transcript yet) was archived by its own id, which `--resume`
cannot find. Both now fork the parent again."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = "11111111-1111-4111-8111-111111111111"
FORK = "22222222-2222-4222-8222-222222222222"
PANE = "AAAAAAAA-0000-0000-0000-000000000001"
FORK_ARGV = ["claude", "--dangerously-skip-permissions", "--resume", PARENT, "--fork-session"]


def load(name, path):
    tmp = os.path.join(tempfile.mkdtemp(), name + ".py")
    shutil.copy(path, tmp)
    spec = importlib.util.spec_from_file_location(name, tmp)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


a = load("agterm_archive_fork", os.path.join(HERE, "agterm-archive"))
f = load("agterm_fork_fork", os.path.join(HERE, "..", "agterm-fork", "agterm-fork"))


def setup(record=None, transcripts=()):
    root = tempfile.mkdtemp()
    live = os.path.join(root, "live")
    proj = os.path.join(root, "projects", "-proj")
    os.makedirs(live)
    os.makedirs(proj)
    for sid in transcripts:
        open(os.path.join(proj, sid + ".jsonl"), "w").close()
    if record:
        with open(os.path.join(live, PANE + "-left.json"), "w") as fh:
            json.dump(record, fh)
    for mod in (a, f):
        mod.LIVE_DIR = live
        mod.PROJECTS = os.path.dirname(proj)


def test_resume_id_ignores_a_fork_argv():
    assert a.resume_id(FORK_ARGV) is None
    assert a.resume_id(["claude", "--resume", PARENT]) == PARENT
    assert a.resume_id(["codex", "fork", PARENT]) is None
    assert a.resume_id(["codex", "resume", PARENT]) == PARENT
    assert f.resume_id(FORK_ARGV) is None
    assert f.resume_id(["claude", "--resume", PARENT]) == PARENT


def test_unused_fork_is_forked_again():
    setup({"agent": "claude", "claude_session_id": FORK, "fork_of": PARENT,
           "source": "fork"}, [PARENT])
    p = a.pane_record(PANE, "left", FORK_ARGV, "/proj")
    assert p["claude_session_id"] == FORK and p["fork_of"] == PARENT
    assert a.boot_line(p) == \
        "claude --resume %s --fork-session --dangerously-skip-permissions" % PARENT


def test_used_fork_resumes_itself():
    setup({"agent": "claude", "claude_session_id": FORK, "fork_of": PARENT,
           "source": "Stop"}, [PARENT, FORK])
    p = a.pane_record(PANE, "left", FORK_ARGV, "/proj")
    assert a.boot_line(p) == "claude --resume %s --dangerously-skip-permissions" % FORK


def test_record_without_fork_of_falls_back_to_the_argv():
    setup({"agent": "claude", "claude_session_id": FORK, "source": "fork"}, [PARENT])
    p = a.pane_record(PANE, "left", FORK_ARGV, "/proj")
    assert p["fork_of"] == PARENT
    assert "--fork-session" in a.boot_line(p)


def test_fork_without_hook_record_never_resumes_the_parent_itself():
    setup(None, [PARENT])
    p = a.pane_record(PANE, "left", FORK_ARGV, "/proj")
    assert p["claude_session_id"] is None
    assert a.resumable(p)
    assert a.boot_line(p).startswith("claude --resume %s --fork-session" % PARENT)


def test_cleared_fork_pane_is_not_a_fork():
    other = "33333333-3333-4333-8333-333333333333"
    setup({"agent": "claude", "claude_session_id": other, "source": "Stop"}, [other, PARENT])
    p = a.pane_record(PANE, "left", FORK_ARGV, "/proj")
    assert "fork_of" not in p
    assert a.boot_line(p) == "claude --resume %s --dangerously-skip-permissions" % other


def test_old_archive_entry_still_resumes():
    assert a.boot_line({"agent": "claude", "claude_session_id": FORK, "flags": []}) == \
        "claude --resume %s" % FORK


def test_agterm_fork_of_an_unused_fork_forks_its_parent():
    setup({"agent": "claude", "claude_session_id": FORK, "fork_of": PARENT,
           "source": "fork"}, [PARENT])
    assert f.source_id(PANE, "left", "claude", FORK_ARGV) == PARENT
    setup({"agent": "claude", "claude_session_id": FORK, "source": "Stop"}, [PARENT, FORK])
    assert f.source_id(PANE, "left", "claude", FORK_ARGV) == FORK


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
