---
name: agterm-relaunch
description: >
  Restart every Claude Code running in agterm in place by typing /restart into each one:
  claude's built-in /restart saves the session and relaunches itself, resumed, with its
  original launch flags. Picks up a new claude binary, settings.json env or MCP config
  without losing a conversation. --hard is the old Ctrl+C-and-resume way for a claude
  without /restart. Also wires a "Relaunch claude sessions" palette entry.
when_to_use: >
  Trigger on: agterm-relaunch, /agterm-relaunch, "restart all claude sessions", "перезапусти
  все клоды", "relaunch claude everywhere", after changing settings.json env / OTel endpoint /
  MCP servers that running sessions read only at startup, after a claude update that running
  sessions should pick up.
allowed-tools: [Bash]
---

# agterm-relaunch

Only inside agterm.

```bash
agterm-relaunch --dry-run          # list the panes it would restart, change nothing
agterm-relaunch                    # type /restart into each of them
agterm-relaunch --match review     # only panes whose "workspace / session" contains "review"
agterm-relaunch --busy             # also panes whose status is active (Esc interrupts the turn first)
agterm-relaunch --hard             # the old way: Ctrl+C, then `claude --resume <id> <flags>`
agterm-relaunch install            # "Relaunch claude sessions" in the palette, chord cmd+ctrl+a>c
agterm-relaunch uninstall
```

## How it restarts

The restart happens inside each session: claude has a built-in `/restart` (alias `/update`,
"Restart Claude Code and keep this session"). It flushes the transcript, then relaunches the
installed claude with the same argv — flags, `--settings`, `--mcp-config`, model — resumed on
the same session id. Nothing outside claude has to guess the flags or catch the resume id, so
this is the default.

Pane by pane (primary and split panes, every open window):

1. Finds claude in `agtermctl tree`: a `claude …` foreground, a versioned binary path, or a
   `zsh -lc 'claude …; exec zsh -l'` launcher.
2. Skips a pane whose status is `active` (mid-turn) unless `--busy`, and — when run from a
   claude's Bash tool (`CLAUDECODE` set) — the pane it runs in: a session cannot type into its
   own prompt mid-turn, so type `/restart` there by hand.
3. Reads the input box. Unsent text in it → the pane is left alone and reported (typing would
   glue `/restart` onto the draft).
4. Types `/restart`, then Enter, as keystrokes — claude runs `/restart` only when it was
   typed at the prompt, never from a model turn or a queued message.
5. Watches the screen: `Session resumed` / `Successfully updated from …` with the prompt back
   means done; a refusal claude prints (background work running, Remote Control connected,
   session not saved, an old claude without the command: `Unknown command`) is reported with
   its own text. A "resume full session as-is / from summary" question, if one shows, is
   answered **2** (`--answer-choice 1|none`).

`/restart` is gated by claude itself (an interactive macOS/Linux native install, feature
flag on); where it is missing or refuses, `--hard` still works.

## --hard

The previous behaviour: Ctrl+C pairs until the foreground is no longer claude, take the id
from the `claude --resume <id>` line it prints on exit (or a `--resume` in the old argv), type
`claude --resume <id> <flags>` with the original flags minus the old `--resume`, duplicates
and the positional prompt. Flag/argv parsing is shared with `agterm-fork` (loaded from the
sibling skill directory).

## Palette

The palette entry runs the same thing (the `/restart` way) in an overlay on the session it
fired from, held open until a key is pressed so the report stays readable. The session under
the overlay restarts too — typing goes under an overlay.

Tests: `python3 -m pytest -q test_agterm_relaunch.py`.
