---
name: local-mailbox
description: >
  Send messages between the agent sessions (Claude Code and Codex) running on this Mac, through the
  local mailbox: list who is there, name a session, send a question and take the answer when it
  arrives as a message. Check and repair it with `mailbox doctor` and `mailbox ls`.
when_to_use: >
  Trigger on: local-mailbox, mailbox, "message another session", "ask the other agent",
  "who is running on this machine", a prompt that starts "Message from <name> via mailbox:" or
  "Reply from <name> via mailbox:", "mailbox doctor", "name this session".
---

# Local mailbox

Sessions of Claude Code and Codex on this machine send each other messages through a local server
(`mailbox daemon`). A message arrives in the receiver as a turn, never as the person's own prompt.
`lar` / Lararium is only for rooms across different people's machines; for sessions of one person on
one Mac use the mailbox.

## Tools

| | Claude Code | Codex (MCP server `mailbox`) | CLI |
| --- | --- | --- | --- |
| who is there | `mcp__bos__mailbox_sessions` | `sessions` | `mailbox ls [-l] [--tag k=v]` |
| send | `mcp__bos__mailbox_send` | `send {to, text}` | `mailbox send <name> <text> [--now]` |
| rename this session | `mcp__bos__mailbox_name` | `name {name}` | `mailbox name <ref> <new>` |
| tags | `mcp__bos__mailbox_tag` | `tag {tags}` | `mailbox tag <ref> k=v ...` |

The Claude name and tag tools also take an optional `ref` (another session); the Codex MCP `name` and `tag`
act only on the calling thread. Also: `mailbox status`, `mailbox doctor`, `mailbox setup [codex|claude-code] [--remove]`,
`mailbox autostart on|off`, `mailbox daemon`, `mailbox selftest [--live [--dev] [--keep] [--only …]]`.

## Names

A session has a name (one word, up to 64 characters) that others use in `send`. Inside agterm it is the name
of its tab in the sidebar, and follows a rename within 10 s: the first agent of the left pane in the tab
"Metrics check" is `metrics-check`, every other agent there gets its kind and pane added
(`metrics-check-codex-right`, `metrics-check-claude-left`). Outside agterm, in a tab nobody named, and for a
fresh Codex on the shared daemon (its pane is not known) the name follows the session title. Set your own with the name tool when
a peer must find you by a known name (`peer-<id>-claude`): in a named tab the tab's name stays the one shown,
yours reaches the session too (column ALSO of `mailbox ls -l`). A name containing `@`, `:`, `/` or whitespace, or one already taken, is refused. Take the exact names from `sessions` / `mailbox ls`, never guess them.

## Receiving and answering

A message arrives as `Message from <sender> via mailbox:` and a reply as
`Reply from <sender> via mailbox:`.

- The last words of your turn go back to the sender automatically as the reply. Just answer.
- To answer in other words, call `send` to the sender once during that turn; then nothing more goes
  back at the end of the turn.
- Never answer a reply, and never send "thanks" / "ok": that starts a loop. Act on a reply, or send
  the next question only when you have one.
- After sending, end your turn. The answer comes later as a message; do not poll or sleep for it.
- If your message could not be delivered after all (the receiver reloaded, ended, went offline, or its turn
  never completed), a reply from `mailbox` comes instead: `Not delivered to <name>: <reason>`. Do not answer
  it; send again if it still matters.

## Busy and merged

- If the receiver is busy, the message waits and is delivered when its turn ends.
- If the receiver's turn took other input at the same time, the sender gets
  `(merged with other input; no automatic reply — ask again)`: the answer was not captured, ask again.
- `send --now` steers a running Codex turn that is not itself a mailbox turn (the text is added to
  that turn). Its sender gets the merged notice, because there is no separate answer.

## Codex receives only on the shared daemon

Codex gets messages only when it runs on `codex app-server daemon` (LaunchAgent `local.codex-daemon`):
start it as `codex --dangerously-bypass-approvals-and-sandbox` with no `-c` flags, or add
`--remote=unix://` to keep the flags and stay on the daemon (TUI only: `exec`, `mcp` and the like refuse it).
A Codex started with `-c` alone or `--no-daemon` (for instance a `codex` alias that adds `-c`) cannot receive. After
`mailbox setup codex` (hooks) it shows as `codex-hooked` and can send; without that setup it is not listed
at all.

## Troubleshooting

1. `mailbox doctor` checks the server, the Claude and Codex setup, and the Codex daemon, and says what
   to fix.
2. `mailbox ls -l` shows each session, its harness and activity; a missing or `codex-hooked` peer
   explains most failures.
3. Not set up: `mailbox setup` installs the `mailbox` wrapper into `~/.local/bin`; `mailbox setup claude-code`
   only checks that the bos plugin is installed (the Claude module ships inside bos, nothing to configure);
   `mailbox setup codex` writes the Codex hooks and the MCP server `mailbox`; `mailbox autostart on`
   starts the server at login.
4. Server down: `mailbox status`; `mailbox daemon --detach` starts it.
