---
name: codex-peer
description: >
  Talk to a Codex agent in the right pane of this agterm split through the Lararium mailbox:
  start it there if it is not running, give both sessions known names, send it a question or a
  review request, and take its answer when it arrives as a message. Claude stays the only writer;
  Codex reads and answers.
when_to_use: >
  Trigger on: codex-peer, /codex-peer, "ask the codex in the other pane", "agree it with Codex",
  "Codex reviews before me", "get a second opinion from Codex in the split", a flow step that says
  to agree something with Codex in the right pane, or a prompt that starts "Reply from
  …:peer-…-codex via Lararium".
---

# Codex in the other pane, over Lararium

A Codex session in the right pane of this agterm split, reached through Lararium session
messages (`lar send` / the lararium MCP tool `send`). Messages arrive in the other session as
Lararium messages, never as the person's prompt, and the answer comes back the same way.

## Names

Both panes share one `AGTERM_SESSION_ID`. Take its first 8 characters in lowercase:

```bash
P=peer-$(printf %s "$AGTERM_SESSION_ID" | cut -c1-8 | tr A-Z a-z)   # e.g. peer-d7393320
```

- this Claude session is `$P-claude`: set it with the lararium MCP tool `name` once per session;
- the Codex session is `$P-codex`: Codex names itself when you start it (below).

Check with `lar ls | grep "$P-"`.

## Is the Codex there and reachable?

`lar ls -l | grep "$P-codex"`:

- **listed** — go to *Talk*.
- **not listed, the right pane runs a shell or nothing** — start it (next section).
- **not listed, a Codex already runs in the right pane at an empty prompt** (a flows `peer` role
  spawns one with no prompt) — it has not registered yet: type the first prompt from *Start it*
  into it.

A Codex the person started with `-c` overrides (their `codex` alias adds one) or `--no-daemon` runs
its own server: it registers and can send, but Lararium cannot deliver to it, and `lar send` says
"only the person's prompt reaches it". Then ask the person to quit it and let you start one as
below; do not keep typing into it.

## Start it

Lararium delivers only to a Codex on the shared daemon (`codex app-server daemon`, kept up by the
LaunchAgent `local.codex-daemon`; `lar doctor` shows `✓ Codex daemon`). A plain
`codex --dangerously-bypass-approvals-and-sandbox` joins it; any `-c` flag keeps it off.

```bash
agtermctl session split visibility on --target "$AGTERM_SESSION_ID"
agtermctl session type --target "$AGTERM_SESSION_ID" --pane right \
  "cd $(printf %q "$PWD") && /bin/zsh -lc 'codex --dangerously-bypass-approvals-and-sandbox'"$'\r'
```

`zsh -lc` keeps the person's `codex` alias (which adds `-c`) out. Read the pane
(`agtermctl session text --target "$AGTERM_SESSION_ID" --pane right`): Esc skips an "Update
available" screen; "Trust this folder?" is the person's call. At its empty prompt, type the first
prompt — text, then Enter alone:

```bash
agtermctl session type --target "$AGTERM_SESSION_ID" --pane right "You are the reviewer paired with \
the Claude session $P-claude in the other pane. Give this Lararium session the name $P-codex with \
the lararium MCP tool name. Messages from that Claude arrive as Lararium messages. Answer each one in \
your own final message of that turn: Lararium sends that answer back by itself. Never use the send \
tool to answer, and never answer a reply or an acknowledgment: that starts a loop. You only read and \
answer; you do not edit files, commit or run anything that changes state. Now reply READY."
sleep 1; agtermctl session type --target "$AGTERM_SESSION_ID" --pane right $'\r'
```

A Codex registers with Lararium only once its first prompt runs; this one does it. Wait until
`lar ls` lists `$P-codex`.

## Talk

Send with the lararium MCP tool `send` (or `lar send "$P-codex" "<text>"`), then **end your turn**:
the answer arrives as a prompt "Reply from <machine>:$P-codex via Lararium: …". Never poll, never
sleep for it.

How replies work, and why it matters: a message starts a turn in the receiver, and the final answer
of that turn goes back to the sender by itself, as the reply. A reply never starts another reply.
But a `send` called from inside a turn is a new message, and it does. So:

- a reply you receive needs nothing back: act on it, or `send` the next question only when you
  have one. Never `send` "thanks", "noted" or "OK";
- when Codex messages you first ("Message from …-codex via Lararium"), answer in your own final
  message, not with `send`;
- tested 2026-12-06: a Codex told to answer with `send` and a Claude acknowledging each reply kept
  each other busy until one was interrupted. Inside a flows step, end the turn with `flow wait --note "talking with codex"`; the
reply wakes you.

- Write in English and make each message stand alone: what to look at (paths, a commit range,
  `git diff <base>...HEAD`), what you want (numbered findings, a verdict), what to be hard on, and
  what was already decided by the person, so Codex does not argue it again.
- Long material goes into a file under the shared folder (or your scratchpad, by absolute path);
  the message names the file.
- Take what is right; where Codex is wrong, answer in one located message. The person's explicit
  request wins over Codex, and you say so. A point you cannot settle goes to the person with both
  positions.
- You are the only writer. Codex only reads.

## When it fails

- `lar send` answers "is a Codex run with its server inside its terminal" — that Codex is off the
  daemon: see *Is the Codex there*.
- `lar doctor` shows `✗ Codex daemon` — `launchctl kickstart gui/$(id -u)/local.codex-daemon`
  (or `codex app-server daemon start` from a shell without `AGTERM_*` in its environment: the
  daemon keeps the environment it was started with and hands it to every Codex hook).
- No answer for a long time: read the right pane; Codex may be stuck on a screen of its own.
