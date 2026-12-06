# Local mailbox — design

Date: 2026-12-06. Status: draft for Igor's approval.

## Intent

Agent sessions on one Mac (Claude Code and Codex) must be able to message each other by name: a Claude in
one agterm pane asks the Codex in the other pane for a review and gets the answer back as a message, even when
the receiver is idle. Today this runs on Lararium (`lar`), which is airSlate's internal, closed tool. Igor wants
his own tooling free of it: **Lararium stays only for cross-person rooms; everything same-machine moves to a
mailbox of our own, shipped in the public `bos` plugin.**

Igor's instruction: **take over Lararium's architecture in full, but only its same-machine communication part.**

## Goals

- A local mailbox with the same architecture as Lararium's same-machine part: one local server per user,
  session registry with names, delivery into running and idle Claude Code and Codex sessions, replies, CLI,
  tools for the agents, start at login.
- Replace every place that uses `lar` for same-machine messaging: `bos:codex-peer` and through it
  `reels-plan` (reels), the flows `obs-investigate` / `bff-investigate` steps, `pdfworker-contribute`.
- Full automated test coverage, plus a **live regression suite that runs inside agterm** with real Claude and
  Codex sessions, which must pass before anything is switched over.
- Works on Igor's Mac and Dasha's MacBook (both arm64, Claude Code 2.1.337, Codex CLI 0.166–0.172).

## Non-goals

- Anything across machines or people: central server, pairing, sign-in, rooms, browser page, sharing, feeds,
  Collegium, mods marketplace, dictation, accounts/profiles, remote start, terminals holding.
- Listing past sessions from harness history files (`lar sessions`): discovery, not communication.
- Replacing Lararium for rooms. `lar` keeps running on Igor's Mac for rooms.
- Windows/Linux. macOS only (launchd); keep the code portable where it costs nothing.

## Anti-goals

- **No Lararium code.** Lararium is closed company code; `beware-of-skills` is public (MIT). Nothing is copied:
  no source, no tests, no ADR or doc text, no fixtures. We re-implement from this design, which describes the
  architecture in our own words. The builder must not open `~/other/lararium` while writing code.
- No second source of truth for names that drifts from the sessions themselves.
- Never inject a message as if the person typed it.
- Never a reply loop between two agents.

## Constraints

- `bos` has no build step today; scripts run with the system `/usr/bin/python3` (3.9 on macOS). Anything we add
  must run on a stock Mac with Claude Code and Codex installed, with no `pip install`.
- Claude Code delivery uses the plugin **modules** API (`"modules": [...]` in the plugin's `hooks.json`, a JS
  module exporting `register(on)` with the `$` host). It is not in Claude Code's public docs, but it works on
  2.1.337 on both Macs (Lararium's plugin runs on it), and the `plugin-authoring` skill documents it. Pin the
  host API we use in one place and check it in the live suite.
- Codex delivery uses the Codex **app-server control socket** (`$CODEX_HOME/app-server-control/app-server-control.sock`,
  WebSocket over a Unix socket, JSON-RPC), i.e. the shared `codex app-server daemon` (LaunchAgent
  `local.codex-daemon` already exists on both Macs). Codex may change this protocol between versions.
- Lararium and the mailbox run side by side on Igor's Mac and attach to the same Codex daemon; they must not
  interfere (different names, files, tool names, MCP server names).

## Approaches considered

1. **Mirror Lararium's local architecture: a local server + harness adapters (chosen by Igor).**
   One per-user server process holds the registry and queues; a Claude Code plugin module and a Codex
   app-server adapter deliver; CLI and agent tools talk to the server. Costs a long-running process, buys
   immediate delivery to idle sessions, one place for names, liveness and the reply rule.
2. Folders as mailboxes, no server: each session watches its own inbox folder. Simpler, but every client
   re-implements names, liveness and the reply rule; rejected by Igor in favour of full parity.
3. Typing into agterm panes (`agtermctl session type`). Works without any server and even for an in-terminal
   Codex, but looks like the person's prompt and races with their typing. Not a delivery path; at most a
   manual fallback mentioned in docs.

## Architecture

Names below are the builder's to keep or change, but the parts and their behaviour are decided.

### Components

- **`mailbox` CLI + server** — one Python 3.9-stdlib program in `plugins/bos/bin/mailbox` (with a small package
  beside it if needed). `mailbox daemon` is the server; every other subcommand is a client.
- **Claude Code plugin module** — JS module in the `bos` plugin, listed under `"modules"` in its `hooks.json`.
- **Codex adapter** — inside the server: a client of the Codex app-server control socket.
- **Codex MCP server** — served by the server on its Unix socket; `mailbox mcp` is the stdio bridge Codex runs.
- **Skill `bos:local-mailbox`** — how agents use it (send, names, reply rule); `bos:codex-peer` is rewritten on
  top of it.

### Server process

- One per user. State folder `~/.local/state/mailbox/` (override with `MAILBOX_HOME`).
- Single instance by an exclusive non-blocking `flock` on `daemon.lock`. A second start pings the running one
  for up to ~5 s: answers → exit "already running"; lock freed → take it; neither → fail.
- Files (all user-only, written atomically temp+rename; fsync for queues):
  - `daemon.json` — port, pid, version, protocol number; written **last**, after both listeners are bound.
  - `token` — 32 random bytes hex, created once, reused.
  - `daemon.sock` — Unix socket for the CLI, the stream and Codex MCP; stale one removed at start; path length
    checked.
  - `names.json` — names, aliases and tags by session id.
  - `sessions/<id>.json` — per-session queued deliveries and last-turn state, to survive a server restart.
  - `daemon.log` — capped (truncate past 1 MiB).
- Listeners: **TCP `127.0.0.1:<random>`** for the Claude module (its host can only `fetch` HTTP over TCP) and the
  **Unix socket** for everything else.
- Starts: (1) at login via LaunchAgent `local.mailbox` (`RunAtLoad`, `KeepAlive` unless clean exit), written by
  `mailbox autostart on`; (2) on first use — the Claude module or any CLI command starts it detached
  (`setsid`, stdio to null, stderr to the log, cwd home) and polls ping up to 10 s. A detached child must not
  keep the module's pipes open.
- Never exits by itself. Stops on `mailbox daemon stop`, signal, logout. A 10 s tick ends Claude Code sessions
  offline for over an hour (no `end` came: closed pane, crash; reason "offline"; after a gap in ticks — the Mac
  slept — the hour starts again) and prunes sessions ended more than an hour ago. On shutdown: remove
  `daemon.json` and the socket.
- Restart recovery: Claude modules get 404 on heartbeat and register again; the Codex adapter reconnects and
  re-lists threads; queued deliveries reload from `sessions/*.json`. Codex deliveries in flight are kept there
  too, per thread (`deliveries`: message, client id, turn id once known, state `intent-sent` — written before
  `turn/start`/`turn/steer` goes out — or `taken`). On start the adapter resumes such a thread with its turns:
  a `userMessage` with our client id means taken, and that turn is watched for the answer (or its answer is sent
  at once if it already ended); none means Codex never saw it, and the message goes back to the front of the
  queue. The same check settles a `turn/start` whose answer was lost with the connection.

### Local protocol

- HTTP/1.1 + JSON, bodies ≤ 1 MiB, on both listeners. A versioned protocol number in `daemon.json`; the module
  sends its number on register; a newer module than the server gets 409 and steps down to the oldest supported.
- **TCP guard** (module routes), in order: `Host` must be `127.0.0.1:<port>` or `localhost:<port>` (else 403);
  any `Origin` header → 403; `Authorization: Bearer <token>` compared in constant time (else 401). The token never
  appears on a command line, in env or logs. The Unix socket has no token; its 0600 mode is the protection.
- Module routes: `register` (session id, harness, cwd, module version, protocol, per-load random id → assigned
  name, path of the `mailbox` binary), `heartbeat` (every 5 s; 404 = register again), `event` (turn start/end,
  prompt, answer — liveness only, no content kept), `delivery` (fate of a delivered message by id: taken /
  refused / held), `send`, `name`, `tag`, `sessions`, `end` (with the load id; an end from a load that no
  longer holds the session is a no-op). Every report carries the load id and an increasing
  sequence number; stale turn reports are dropped, delivery reports never.
- **Receiving**: the module cannot hold a socket, so it spawns `mailbox stream <session-id>`, which does a
  long-lived `GET /stream/<id>` on the Unix socket and prints NDJSON: a ping at once and every 10 s, then
  `message` items (id, sender name/harness, kind message|reply, text). A failed write requeues the item at the
  front. The module restarts the stream after 3 s if it dies.
- CLI socket routes: `status`, `sessions`, `send` (sender "mailbox", always kind message), `name`, `tag`,
  `stream/<id>`, `mcp`, `shutdown`.

### Session registry

- Identity: the harness session id (Claude Code session id, Codex thread id), plus a short code (hash of the id,
  base32, ≥5 chars, longer on collision) for typing.
- Provisional name: folder basename + `-<git branch>` (no branch or detached HEAD → folder only); `@ : /` → `-`;
  empty → `session`. Collisions get `-2`, `-3`…
- **Name follows the title**: when the harness has a title (Claude's `/rename` or generated title, Codex thread
  name), the name becomes its slug (lowercase, any script's letters and digits kept — no transliteration — other
  runs → one `-`, ≤ 32 chars). Old names stay as aliases (≤16) until the session ends. A name set explicitly by
  a person or an agent is never replaced by a title.
- Rename: one word, ≤ 64 chars, no whitespace/control/`@`/`:`/`/`; refused if held by a live session as name or
  alias. Names are kept per id; a restarting session gets its saved name back if free. **A name is never
  re-pointed** to a different session while its owner may still come back; a new session may take it only when
  free.
- Resolution order: exact id → exact name → alias → id prefix (≥6) → short code. Ambiguity or a miss fails with
  the list of live names.
- Tags: key/value, ≤ 8, stored with the name.
- Liveness: offline after 15 s without heartbeat/any call. Activity running / waiting (a dialog open) / idle,
  from the module's turn and dialog events and the Codex adapter's thread status — not from Claude Code's
  internal process files.

### Claude Code side (plugin module)

- `session.start`: read `daemon.json`, register; if the server is not reachable, start it detached and register
  again; start the heartbeat. `session.end`: reason `clear`/`resume` → end the old id and register the new one at
  the next prompt or heartbeat (no `session.start` fires for it); otherwise post `end`.
- **Delivery**: each stream item is framed and handed to `$.prompt.submit({text})` **without `asUser`** — Claude
  Code waits until the session is idle, then starts a turn, and marks it as the plugin's prompt, not the
  person's. First line: `Message from <sender> via mailbox:` or `Reply from <sender> via mailbox:`. A text that
  starts with `/` gets a zero-width space prepended (a plugin prompt starting with `/` is refused or executed).
- **One prompt at a time**: the module hands Claude Code one of its prompts, waits until it is taken or refused,
  then the next (consecutive plugin prompts can be merged into one turn otherwise). Items handed again after a
  server restart are deduped by id. Unconfirmed delivery reports (≤64) are resent after re-register.
- **Reply rule**: the frame of a message tells the agent its last words of the turn go back as the reply. The
  module matches the turn to the message at `turn.start` (turn text contains the framed text), and at
  `turn.complete` sends the turn's answer (or "(the turn ended without an answer text)") as kind `reply`. If the
  agent called `send` to that same sender during the turn, that call is the reply and nothing is sent at turn
  end. A turn started by a reply sends nothing back.
- Busy note: the sender is told when the target is mid-turn or waiting on a dialog ("queued: …").
- **Tools**: `$.tool.register` (not deferred) for `mailbox_sessions`, `mailbox_send`, `mailbox_name`,
  `mailbox_tag`, served in the module's own `tool.call` hook → shown as `mcp__bos__mailbox_<tool>` (the plugin's
  name is the prefix). No MCP server needed on the Claude side. Codex gets the same four tools (`sessions`,
  `send`, `name`, `tag`) from the MCP server `mailbox`.
- Status line: name, or "mailbox not reachable".

### Codex side (adapter in the server)

- Connect to the control socket (`$CODEX_CONTROL_SOCKET`, else `$CODEX_HOME/app-server-control/app-server-control.sock`),
  WebSocket, JSON-RPC; `initialize` as client `mailbox`, then `initialized`. Reconnect on loss.
- Poll `thread/loaded/list` every 5 s; follow each thread with `thread/resume` (a thread with no history fails
  until its first prompt: retry on the next polls, then every 30 s, and immediately on thread/turn
  notifications); learn `cwd` from the result; `thread/unsubscribe` after 30 s free so we do not keep it loaded;
  `thread/closed` ends the session; `thread/status/changed`, `turn/started`, `turn/completed` mark busy.
- **Delivery loop**, one item at a time per thread: wait until the thread is not busy (`turn/start` on a busy
  thread silently joins the running turn), re-subscribe if needed, `turn/start` with the framed text and a
  `clientUserMessageId` of `mailbox-message-<id>`; a `userMessage` item with that id confirms the take; wait for
  that turn's `turn/completed` (5 retries 3 s apart on errors). After 15 min the thread's next item may go
  (the worker stops waiting), but the turn stays watched: its `turn/completed` still sends the reply; if the
  thread closes first, the sender gets the not-delivered notice.
- **Replies**: take the turn's last non-commentary agent message and send it as kind `reply` to the sender
  (blank → "(the turn ended without an answer text)"). Nothing is sent back for a reply, a CLI message, or when
  the agent already answered through the MCP `send`. (Codex's sandbox can block the agent from reaching the
  socket, so the automatic reply is the main path.) Codex has no "from plugin" marking; the frame text is the
  only marker.
- **MCP for Codex**: `/mcp` on the Unix socket — streamable HTTP without sessions, one JSON-RPC message per POST;
  the caller is identified by `params._meta.threadId`, which must be a live Codex thread. `mailbox mcp` is a stdio
  bridge (answers `initialize`, `tools/list`, `ping` itself, forwards the rest). Tools: `sessions`, `send`,
  `name`, `tag`.
- **In-terminal Codex** (started with any `-c` or `--no-daemon`, e.g. Igor's `codex` alias): has no control
  socket, so it **cannot receive**. With `mailbox setup codex` hooks it is registered (visible in `mailbox ls`,
  can send through MCP); deliveries to it are refused with a clear reason. (Lararium's "type into a tmux pane"
  exception is out of scope.)
- Send-now: `turn/steer` with `expectedTurnId` on the running turn, for `mailbox send --now`.

### Message semantics

- Kinds `message` and `reply`; sender recorded as name + harness.
- **Loop prevention enforced by the server**: delivering a message increments `owed[sender]` on the target; a
  reply is accepted only if the replier owes the target, and decrements it. So a reply to a reply, a second
  reply, an unprompted reply and a reply to the CLI all fail. Self-send refused. Clients follow the same rule.
- Failures, never guessed and never queued for an absent target: unknown name (with live names), ambiguous
  name, offline, no stream, restarting ("send again in a moment"), in-terminal Codex, empty text.
- Ended target: its queue is dropped, waiting items marked not delivered with the reason.
- **Not-delivered notice**: a message from a session that ends `refused` (prompt refused, session reloaded,
  Codex did not take or confirm it) or `removed` (target ended or went offline) puts a notice in the sender's
  queue: kind `reply` from `mailbox`, text `Not delivered to <name>: <reason>`. It bypasses `owed` and creates
  none, so it never loops; a notice that fails is only logged. CLI senders and replies get none; failures at
  send time are answered synchronously instead.
- Message states tracked by id: queued → at the session → taken | refused | removed. Queues persisted per session
  and handed again under the same id after a server restart. At-most-once into the model.
- Request cap 1 MiB.

### CLI

`mailbox ls [-l] [--tag k=v]`, `mailbox send <name> <text…> [--now]`, `mailbox name <ref> <new>`,
`mailbox tag <ref> k=v…`, `mailbox status`, `mailbox doctor` (binary on PATH, server running, autostart,
Claude plugin module loaded, Codex daemon reachable and followed, Codex MCP and hooks configured),
`mailbox setup claude-code|codex [--remove]`, `mailbox autostart on|off`, `mailbox daemon [--detach|stop|--log]`,
`mailbox stream <id>`, `mailbox mcp`, `mailbox selftest [--live]`.

- `setup claude-code`: nothing to write — the module ships in `bos`; checks the plugin is installed and current.
- `setup codex`: adds `[mcp_servers.mailbox]` (command `mailbox mcp`, tools auto-approved) to
  `~/.codex/config.toml` as a text edit validated by a TOML parse (keep other content and file mode; refuse an
  unparsable file; replace our table in place) and our hook entries to `~/.codex/hooks.json` without reordering
  other tools' entries. `--remove` undoes only ours.
- Install: `~/.local/bin/mailbox` symlink to the plugin's bin (as the other bos tools do), done by
  `mailbox setup`.

## Testing

Everything is covered by automated tests; the live suite proves it on real harnesses.

- **Unit (Python `unittest`, stdlib)**: registry (provisional names, collisions, title slugs incl. Cyrillic,
  aliases, rename rules, never re-pointed, restart keeps names, resolution order, tags), reply rule (every
  owed/not-owed case), queues and requeue, message states, persistence round-trip, TCP guard (host, origin,
  token), protocol version negotiation, size cap.
- **Server process**: state files and modes, single instance, detach, shutdown, stale socket, message between a
  fake module session and the CLI end to end.
- **Codex adapter against a fake app-server** on a Unix socket: follows threads, retries a fresh thread, holds a
  delivery while a turn runs, leaves a free thread and returns for a delivery, answer extraction, no answer for
  replies/CLI/MCP-answered, steer, reconnect.
- **Claude module (`node --test`) against a fake `$` host**: register/re-register, 409 fallback, stream restart,
  one-prompt-at-a-time, refusal lets the next go, turn↔message match, reply at turn end, send-as-reply, slash
  guard, clear/resume, dedup after restart, delivery-report resend.
- **Contract fixtures**: JSON fixtures for every route, used by both the Python and the JS tests.
- **Live regression suite `mailbox selftest --live`**, run inside agterm: creates its own workspace, starts real
  Claude Code and Codex (on the daemon) sessions in panes, and checks: register and names; Claude → idle Codex and
  answer back; Codex → idle Claude and answer back; Claude → busy target queues then delivers; Claude ↔ Claude;
  rename and send by the new name; no loop after a reply; in-terminal Codex refused with the reason; server
  restart mid-queue; the `codex-peer` pair flow. Prints pass/fail per scenario, writes a report, closes
  everything it started. Must pass on Igor's Mac and Dasha's MacBook before the switch-over.

## Rollout

1. Build in `beware-of-skills` (PR, squash merge), update the installed `bos` for Claude and Codex.
2. `mailbox autostart on`, `mailbox setup codex` on both Macs; run the live suite on both.
3. Rewrite `bos:codex-peer` on `mailbox`; add skill `bos:local-mailbox`.
4. Switch the dependents (reels-plan, the flows steps, pdfworker-contribute, flow-author example) — PRs.
5. Global `~/.claude/CLAUDE.md`: same-machine agent messaging uses `bos` mailbox; `lar` only for cross-person
   rooms.
6. Dasha's MacBook: remove Lararium (`lar machine setup codex --remove`, Claude plugin, LaunchAgent, binary,
   `~/.lararium`), keep the Codex daemon.
7. Igor's Mac: `lar` stays for rooms; remove `lar machine setup codex` there unless rooms need Codex.
8. Docs in `~/pets/life/home-infrastructure`: new `tools/local-mailbox.md`; update lararium, codex-daemon,
   agterm-utils, darias-macbook-pro, the README index.

## Settled after the builder review (author's calls)

1. **Codex not on the daemon (hook-registered).** A second kind of session in the registry. Hooks used:
   SessionStart, UserPromptSubmit, Stop, SessionEnd; each posts `{event, thread id, cwd, pid of the codex process}`
   over the Unix socket via `mailbox hook codex <event>`. Liveness for this kind is not heartbeat-based: live from
   SessionStart until SessionEnd or until its codex pid is gone (checked on the 10 s tick). The MCP route accepts a
   caller whose `_meta.threadId` is either a followed daemon thread or a live hook-registered session. For a Codex on
   the daemon the hooks only refresh activity; the adapter stays the source of truth. Deliveries to hook-registered
   sessions are refused with the reason.
2. **Updates.** `~/.local/bin/mailbox` is a resolving wrapper (repo habit, like `peer-chat.py` used to be) that execs
   the newest installed `bos` copy; the LaunchAgent and `~/.codex/config.toml` point at the wrapper, never at a cache
   path. On register the module sends its version; if it is newer than the server's, the server finishes in-flight
   writes, persists queues and re-execs itself through the wrapper (KeepAlive covers a crash). `mailbox doctor` reports
   a version mismatch. The live suite runs once after a plugin update to check this path.
3. **Side by side with Lararium on Igor's Mac.** Real risk, handled: the Claude module answers only a turn whose
   input is exactly our framed text (if the turn holds other text — the person's or another plugin's prompt — no
   automatic reply is sent and the sender gets "(merged with other input; no automatic reply — ask again)"); the
   Codex adapter claims a turn only by its own `clientUserMessageId`. In addition, `lar machine setup codex --remove`
   on Igor's Mac (Lararium keeps rooms, which do not need Codex). The live suite includes a side-by-side scenario.
4. **Scope.** Dependents and rollout steps 1–8 are part of this work (Igor asked to replace every same-machine use).
   `pdfworker-contribute` uses `lar` only through `bos:codex-peer` (same-machine pair), so it moves with it.

## Left to the builder

File layout inside the plugin, module/route/field names, internal Python structure, how the JS module is built
(plain JS committed, or TS compiled with the output committed and checked in CI), test harness details, log
format.
