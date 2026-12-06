---
name: agterm-relaunch
description: >
  Relaunch the Claude Code sessions running in agterm, one pane at a time, each resumed on
  its own conversation with its original launch flags: the built-in /restart where the slash
  menu really highlights it, otherwise Ctrl+C and `claude --resume <id> <flags>`. Every step
  is checked on the screen and the first anomaly stops the run. Picks up a new claude binary,
  settings.json env or MCP config. Also wires a "Relaunch claude sessions" palette entry.
when_to_use: >
  Only when the person asks for it: agterm-relaunch, /agterm-relaunch, "restart all claude
  sessions", "перезапусти все клоды", "relaunch claude everywhere", after changing
  settings.json env / OTel endpoint / MCP servers that running sessions read only at startup,
  after a claude update that running sessions should pick up.
allowed-tools: [Bash]
---

# agterm-relaunch

Only inside agterm. It types into other people's work — the person's live sessions — so it
is never started on an agent's own initiative.

```bash
agterm-relaunch --dry-run          # the plan per pane; types nothing anywhere
agterm-relaunch                    # relaunch, pane by pane
agterm-relaunch --match review     # only panes whose "workspace / session" contains "review"
agterm-relaunch --busy             # also panes mid-turn (Esc interrupts the turn first)
agterm-relaunch --hard             # never use the built-in /restart, always exit + resume
agterm-relaunch install            # "Relaunch claude sessions" in the palette, chord cmd+ctrl+a>c
agterm-relaunch uninstall
```

## From inside a Claude session

When `CLAUDECODE` is set (a claude's Bash tool), a run without `--yes` only prints the plan
and exits with 2. Show that plan to the person; run with `--yes` only after they agree. `--yes`
also needs a plan printed in the last 30 minutes, otherwise it prints the plan again and exits.
The palette wrapper runs in place (not in an overlay) when `CLAUDECODE` is set, so it cannot
get around this.

## Guards for the whole run

- Panes are done **one at a time**. A STOP ends the run; the panes after it are not touched.
- Another run that started less than 10 minutes ago → refused (`--force` overrides). A run in
  progress holds a lock; a second one at the same time is refused. State:
  `~/.local/state/agterm-relaunch/`.
- The pane the tool runs in (`AGTERM_SESSION_ID` + `AGTERM_PANE`) is never typed into — from
  the palette that is the session the command fired from. Relaunch it by hand.

## Before touching a pane (also what `--dry-run` reports)

- **Session id**: the agterm-backup record `~/.agterm-backup/live/<pane>-<role>.json`
  (`claude_session_id`), else `--resume` in the pane's argv. None → SKIP.
- **Conversation folder**: the transcript `~/.claude/projects/<slug>/<id>.jsonl` must sit
  under the pane's folder slug (`/ . _` → `-`). A conversation started in a repo root and now
  running in a `.worktrees/` folder → SKIP: the built-in /restart refuses it ("Can't restart
  from here") and a resume here would not find it; the person picks the folder.
- Status `active` in the agterm tree → SKIP unless `--busy`.

The dry run cannot know whether the built-in /restart is there (that needs typing), so it
says "decided at run time" and shows the exit + resume command it would type.

## Per pane

1. Reads the input box. `esc to interrupt` on screen → SKIP (or Esc first with `--busy`).
   Leftovers of earlier attempts (`/restart`, `/restart///`, `/bos:agterm-restart`, …) are
   cleared with Ctrl+U and the box is checked empty; any other text → SKIP, left as it is.
2. Types `/restart` and reads the slash menu. Enter is pressed **only** when the highlighted
   row is the built-in: name `/restart`, description starting `Restart Claude Code` or
   `Restart on ` (a `…`-cut description counts by its visible prefix). A skill with
   "restart" in its name, or one that the conversation used earlier and still lists, can rank
   above it — then the input is cleared (Ctrl+U, checked empty) and step 4 is used.
3. Built-in: waits for `Session resumed` under the new `/restart` with the prompt back. A
   refusal claude prints ("Can't restart from here …") → SKIP, claude keeps running.
4. Exit + resume: Ctrl+C twice at the empty prompt.
   - "Background work is running" → Esc (Stay), SKIP: the person's background tasks keep
     running.
   - Otherwise waits for `Resume this session with:` and the shell prompt; the
     `--resume <id>` it printed must equal the expected id and the shell prompt must show
     the pane's folder. Anything else → STOP, claude stays exited, and the report gives the
     `cd <folder> && <command>` to resume it by hand.
   - Types `<original binary> --resume <id> <original flags>`: flags deduplicated (value
     flags as pairs: `--model`, `--effort`, `--permission-mode`, `--allowed-tools`,
     `--settings`, `--mcp-config`, `--add-dir`, …), positional prompts, `--continue`,
     `--fork-session`, `--session-id`, `--worktree` dropped. A bare `claude` or a pinned
     `versions/` path relaunches as `~/.local/bin/claude`. The `zsh -lc 'claude …; exec zsh -l'`
     launcher form is read too. A "resume full session as-is / from summary" question is
     answered **2** (`--answer-choice 1|none`).
5. Verifies: the prompt is back and empty; the status line (`… ➜ <folder> …`) shows the
   pane's folder — a `…`-cut name counts by its prefix, and where the status line is not
   visible the shell-prompt check of step 4 stands; no `⚠ bos` line under the box; typing
   `/restart` lists the built-in (then Ctrl+U, box checked empty). A failed check → STOP.

Report: `OK` / `SKIP <reason>` / `STOP <what to do>` per pane, then totals. Exit code 1 after
a STOP, 2 when the run was refused or only the plan was printed.

## Palette

The palette entry runs the same thing in an overlay on the session it fired from, held open
until a key is pressed. That session itself is skipped (see above).

Tests: `python3 -m pytest -q test_agterm_relaunch.py` (a fake agtermctl with screens built
from real ones).
