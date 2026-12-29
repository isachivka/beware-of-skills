#!/usr/bin/env python3
"""Tests for the live-mode-era behaviour: cd before resume, the per-pane journal and
the pre-launch record rule, and the hook ignoring headless agents."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, fname):
    tmp = os.path.join(tempfile.mkdtemp(), name + ".py")
    shutil.copy(os.path.join(HERE, fname), tmp)
    spec = importlib.util.spec_from_file_location(name, tmp)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def main():
    m = load("agterm_backup_mod", "agterm-backup")
    c = load("capture_mod", "capture.py")
    failures = []

    def check(name, got, want):
        if got != want:
            failures.append("%s\n  got : %r\n  want: %r" % (name, got, want))

    # --- resume line: cd into the agent's own cwd first, quoted -----------------------
    check("cd before resume",
          m.resume_cmd("claude", "SID", ["--model", "sonnet"],
                       cwd="/Users/is/pets/home-app/.claude/worktrees/main-work"),
          "cd /Users/is/pets/home-app/.claude/worktrees/main-work && "
          "claude --resume SID --model sonnet")
    check("cd quoted",
          m.resume_cmd("claude", "SID", [], cwd="/Users/is/it's here"),
          "cd '/Users/is/it'\"'\"'s here' && claude --resume SID")
    check("no cwd -> no cd",
          m.resume_cmd("claude", "SID", []), "claude --resume SID")

    # --- hook: headless agents never touch a pane's record ---------------------------
    check("claude -p is headless", c.interactive(["claude", "-p", "hi"], "claude"), False)
    check("claude --print is headless",
          c.interactive(["claude", "--print", "--resume", "x"], "claude"), False)
    check("claude interactive", c.interactive(["claude", "--model", "sonnet"], "claude"), True)
    check("codex exec is headless", c.interactive(["codex", "exec", "hi"], "codex"), False)
    check("codex interactive", c.interactive(["codex", "resume", "X"], "codex"), True)

    # --- hook: the agent cwd is re-read only when the transcript moved ----------------
    check("first record reads cwd", c.cwd_stale({}, "/p/a/s.jsonl"), True)
    check("same transcript -> keep",
          c.cwd_stale({"agent_cwd": "/a", "transcript_path": "/p/a/s.jsonl"},
                      "/p/a/s.jsonl"), False)
    check("transcript moved -> re-read",
          c.cwd_stale({"agent_cwd": "/a", "transcript_path": "/p/a/s.jsonl"},
                      "/p/a-wt/s.jsonl"), True)
    check("record without cwd -> re-read",
          c.cwd_stale({"transcript_path": "/p/a/s.jsonl"}, "/p/a/s.jsonl"), True)

    # --- journal: pick the record that was current before agterm launched -------------
    launch = m.parse_ts("2026-09-05T12:06:00Z")
    old = {"claude_session_id": "OLD", "ts": "2026-09-05T11:50:00Z", "agent_cwd": "/x"}
    older = {"claude_session_id": "OLDER", "ts": "2026-09-05T09:00:00Z"}
    new = {"claude_session_id": "NEW", "ts": "2026-09-05T12:07:05Z"}
    check("live newer than launch -> last pre-launch journal entry",
          m.pick_record(new, [older, old, new], launch)["claude_session_id"], "OLD")
    check("live older than launch -> live itself",
          m.pick_record(old, [older, old], launch)["claude_session_id"], "OLD")
    check("no pre-launch entry -> live (nothing better known)",
          m.pick_record(new, [new], launch)["claude_session_id"], "NEW")
    check("no journal at all -> live",
          m.pick_record(new, [], launch)["claude_session_id"], "NEW")
    check("no launch time -> live",
          m.pick_record(new, [old], None)["claude_session_id"], "NEW")

    # --- etime parsing (locale-free agterm launch time) --------------------------------
    check("etime mm:ss", m.parse_etime("05:12"), 312)
    check("etime hh:mm:ss", m.parse_etime("01:02:03"), 3723)
    check("etime dd-hh:mm:ss", m.parse_etime("2-01:02:03"), 2 * 86400 + 3723)

    # --- --as-of parsing ---------------------------------------------------------------
    with tempfile.TemporaryDirectory() as d:
        snap = os.path.join(d, "s.json")
        with open(snap, "w") as fh:
            json.dump({"ts": "2026-09-05T12:04:01Z"}, fh)
        check("as-of snapshot file", m.parse_as_of(snap), m.parse_ts("2026-09-05T12:04:01Z"))
    check("as-of iso utc", m.parse_as_of("2026-09-05T12:04:01Z"),
          m.parse_ts("2026-09-05T12:04:01Z"))

    # --- a split's right agent after its left half was closed --------------------------
    lone = {("P", "left"): {}}
    split = {("P", "left"): {}, ("P", "right"): {}}
    check("right record, right half gone -> left",
          m.pane_for(("P", "right"), {("P", "right"): {}}, lone), ("P", "left"))
    check("right record, left has its own record -> no guess",
          m.pane_for(("P", "right"), {("P", "right"): {}, ("P", "left"): {}}, lone), None)
    check("right record, still split -> right", m.pane_for(("P", "right"), {}, split),
          ("P", "right"))
    check("scratch record never moves", m.pane_for(("P", "scratch"), {}, lone), None)
    check("pane gone -> None", m.pane_for(("Q", "right"), {}, lone), None)

    hidden = {"workspaces": [{"name": "W", "sessions": [{
        "id": "p", "split": False, "splitForeground": ["codex"],
        "surfaces": [{"kind": "left"}, {"kind": "right", "visible": False}]}]}]}
    check("hidden right half is still a pane",
          sorted(m._tree_panes(hidden)), [("P", "left"), ("P", "right")])

    # --- a split agterm has not shown since its launch: the tree has no foreground -----
    def unloaded():
        return {"workspaces": [{"name": "W", "sessions": [{
            "id": "p", "split": False, "foreground": ["claude"],
            "surfaces": [{"kind": "left"}, {"kind": "right", "visible": False}]}]}]}
    entries = [
        {"sessionID": "P", "pane": "left", "observation": "running", "leaderPID": 1},
        {"sessionID": "P", "pane": "right", "observation": "running", "leaderPID": 2},
        {"sessionID": "P", "pane": "scratch", "observation": "running", "leaderPID": 3},
        {"sessionID": "GONE", "pane": "left", "observation": "running", "leaderPID": 4},
    ]
    argv = {1: ["wrong"], 2: ["codex", "resume", "X"], 3: ["wrong"], 4: ["wrong"]}
    tree = m.fill_unloaded(unloaded(), lambda: entries, argv.get)
    check("unloaded split shows its live agent",
          [(p[0], p[1], p[6]) for p in m.iter_agent_panes(tree)],
          [("P", "left", "claude"), ("P", "right", "codex")])
    check("restore sees it as running", m._tree_panes(tree)[("P", "right")]["foreground"],
          ["codex", "resume", "X"])
    dead = [dict(entries[1], observation="exited")]
    check("a dead daemon is not a running agent",
          m._tree_panes(m.fill_unloaded(unloaded(), lambda: dead, argv.get))
          [("P", "right")]["foreground"], [])
    check("no zmx answer leaves the tree alone",
          m.fill_unloaded(unloaded(), lambda: None, argv.get), unloaded())
    full = {"workspaces": [{"sessions": [{"id": "p", "foreground": ["-zsh"]}]}]}
    check("nothing missing -> zmx is not asked",
          m.fill_unloaded(full, lambda: 1 / 0, argv.get), full)

    # --- the program in front of a daemon's shell --------------------------------------
    names = {10: ["-zsh"], 11: ["codex"], 12: ["node"], 20: ["zsh", "-lc", "x"],
             21: ["/a/b/claude", "--resume"]}
    table = [(10, 10, 11), (11, 11, 11), (12, 11, 11), (20, 20, 20), (21, 20, 20)]
    check("job in the foreground group", m.leader_foreground(10, table, names.get), ["codex"])
    check("agent under a launcher shell shares its group",
          m.leader_foreground(20, table, names.get), ["/a/b/claude", "--resume"])
    check("leader gone", m.leader_foreground(99, table, names.get), [])
    child = subprocess.Popen(["/bin/sleep", "30"])
    try:
        check("argv is read word for word", m.process_argv(child.pid), ["/bin/sleep", "30"])
    finally:
        child.kill()
        child.wait()

    for f in failures:
        print("FAIL " + f)
    total = 39
    print("%d passed, %d failed" % (total - len(failures), len(failures)))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
