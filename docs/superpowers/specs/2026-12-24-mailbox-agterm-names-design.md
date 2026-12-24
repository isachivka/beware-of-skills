# Mailbox names from agterm tabs: design and plan

Approved by Igor on 2026-12-24.

## Why

A session's mailbox name came from its conversation title, so the tab "Weekly manager" was
`задачи-от-кости-из-slack`. The person sees tabs, not titles: names must be the tabs' names, with no action
from them, for every agent in the tab.

## Naming

| Agent in the tab "Metrics check" | Name |
| --- | --- |
| the first one in the left pane | `metrics-check` |
| Codex / Claude in the right pane | `metrics-check-codex-right` / `metrics-check-claude-right` |
| one started inside the left agent | `metrics-check-codex-left` / `metrics-check-claude-left` |
| one in the scratch pane | `metrics-check-codex-scratch` / … |

- The tab part is the usual slug (≤ 32 characters, emoji dropped). Names still taken get `-2`.
- The tab's name wins over one set by hand; the hand-set name stays as an alias (`mailbox ls -l`, column ALSO),
  so `codex-peer` keeps working. Earlier names stay as aliases too.
- A tab the person never named shows the terminal title: its first agent keeps the title-based name, the others
  get that title plus the suffix.
- The name belongs to the tab: after `/clear` or a new agent in the same tab, it moves from the ended session to
  the new one. It is never taken from a session that has not ended.
- Outside agterm, or while agterm does not answer, nothing changes.

## Approaches

1. **The server reads agterm's tree every 10 s** (chosen): one place, follows renames, nothing to set up.
2. agterm event hooks: must be installed on every Mac.
3. Every session asks agterm itself: dozens of processes doing the same work, and collisions between them.

## How

- The Claude module sends `pane_id` (`$AGTERM_PANE_ID`, null outside agterm) and `pid` when it registers; the Codex
  hook sends `pane_id` next to its `pid`. An agent with another agent among its ancestors is "started inside".
- A session that sent no pane (older module, Codex on the shared daemon) is found by its id in the pane's
  `resume <id>` command line. One with neither keeps its name: a fresh Codex on the shared daemon is such a case.
- `MAILBOX_AGTERM=off` turns it off (unit tests); `mailbox selftest` starts its sessions without `AGTERM_PANE_ID`.

## Plan

- [x] `localmail/agterm.py`: read the tree, detect nesting, plan names (`tests/test_agterm.py`)
- [x] `registry.py`: `place`, `apply_tab`, hand-set names under a tab (`tests/test_registry.py`)
- [x] `server.py`, `hook.py`, `register.js`: send the pane, sync loop (`tests/test_agterm.py`, module tests)
- [x] CLI and tools show the hand-set name; skills; VERSION 0.2.0
- [x] Check against the real agterm
