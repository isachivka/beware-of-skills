# Local mailbox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A same-machine mailbox in the `bos` plugin through which Claude Code and Codex sessions message each other by name, replacing Lararium for local use.

**Architecture:** One per-user Python server (`mailbox daemon`) holds the session registry, queues and the reply rule; a JS plugin module delivers into Claude Code sessions; an adapter inside the server delivers into Codex through the `codex app-server` control socket; CLI and agent tools talk to the server over a Unix socket (and, for the Claude module, loopback TCP with a token).

**Tech Stack:** Python 3.9 stdlib only (`/usr/bin/python3` on macOS), plain JavaScript ES module for the Claude Code plugin module, `unittest`, `node --test`, launchd.

**Spec:** `docs/superpowers/specs/2026-12-06-local-mailbox-design.md` (read it first; this plan only adds the decisions the spec leaves open).

## Global Constraints

- No Lararium code, tests, docs or fixtures. Do not open `~/other/lararium`. Build from the spec only.
- Python 3.9 stdlib only: no `match`, no `X | Y` type syntax, no `tomllib`, no third-party packages.
- The Python package is named `localmail` (a package named `mailbox` would shadow the stdlib module of that name). The CLI file is `plugins/bos/bin/mailbox`.
- State folder `~/.local/state/mailbox/` (override: env `MAILBOX_HOME`); all files mode 0600, written temp+rename (queues also fsync).
- Limits: request body ≤ 1 MiB; name ≤ 64 chars; title slug ≤ 32 chars; aliases ≤ 16; tags ≤ 8; short code ≥ 5 chars; id prefix ≥ 6 chars; unsent delivery reports kept ≤ 64.
- Timings: heartbeat 5 s; offline after 15 s; stream ping every 10 s; stream restart after 3 s; prune tick 10 s, prune ended > 1 h; lock wait ≤ 5 s; detach ping ≤ 10 s; log truncated past 1 MiB; Codex `thread/loaded/list` poll 5 s; fresh-thread retry on next 6 polls then every 30 s; unsubscribe after 30 s free; Codex turn timeout 15 min, 5 retries 3 s apart.
- Protocol number `PROTOCOL = 1`, `MIN_PROTOCOL = 1`.
- Tool names shown to agents: `sessions`, `send`, `name`, `tag` (Claude sees `mcp__mailbox__<tool>`; Codex MCP server name `mailbox`).
- LaunchAgent label `local.mailbox`. Wrapper `~/.local/bin/mailbox`.
- Exact copy (frames and notices):
  - message: `Message from {sender} via mailbox:\n\n{text}\n\n(Your last words of this turn go back to {sender} as your reply by themselves. To answer in other words, send it to {sender} once with the mailbox send tool, and nothing more goes back.)`
  - reply: `Reply from {sender} via mailbox:\n\n{text}\n\n(This is a reply. Do not answer it.)`
  - empty answer: `(the turn ended without an answer text)`
  - merged turn: `(merged with other input; no automatic reply — ask again)`
  - busy note: `queued: {name} is in the middle of a turn; it gets the message when the turn ends`
  - waiting note: `queued: {name} is waiting on a dialog; it gets the message once the dialog is answered`
  - in-terminal Codex refusal: `{name} is a Codex running its own server in its terminal; messages cannot reach it. Start it on the shared daemon (no -c flags) to receive.`

## Review Focus

1. Server restarted while a Claude session is idle with a queued message → message delivered once after re-register, never twice.
2. Two messages to the same Claude session in quick succession → two separate turns, each with its own reply.
3. Person types into a Codex/Claude pane right as a delivery lands (merged turn) → no automatic reply, sender gets the merged-turn notice.
4. Plugin updated while the old server runs → server re-execs on the newer version without losing queues.
5. Cyrillic folder or title → readable Cyrillic name, sendable by that name from CLI and tools.

Each line has its test in the owning task (marked **RF1–RF5**).

---

## File Structure

```
plugins/bos/bin/mailbox                       CLI entry (python3), adds ../mailbox to sys.path, calls localmail.cli.main
plugins/bos/mailbox/localmail/
  __init__.py      VERSION, PROTOCOL, MIN_PROTOCOL, constants above
  paths.py         state paths, atomic_write, read_json
  names.py         provisional_name, slug, check_name, short_code
  registry.py      Session, Registry (identity, names, liveness, resolution, tags, persistence of names)
  messages.py      Message, MessageStore (owed rule, queues, states, per-session persistence)
  frames.py        frame_message, frame_reply, notices (exact copy above)
  guard.py         check_tcp_request
  server.py        Server: lock, listeners, routes, stream, tick, shutdown, re-exec, detach
  client.py        unix-socket HTTP client, ensure_running
  ws.py            minimal WebSocket client over a Unix socket
  codex.py         CodexAdapter
  mcp.py           MCP handler (server side) + stdio bridge
  setup.py         codex config.toml / hooks.json edits, wrapper install, autostart plist, doctor checks
  cli.py           argparse subcommands
  selftest.py      live suite (agterm)
plugins/bos/mailbox/tests/                    unittest: test_names.py test_registry.py test_messages.py test_guard.py
                                              test_server.py test_ws.py test_codex.py test_mcp.py test_setup.py
                                              fakecodex.py (fake app-server), util.py
plugins/bos/mailbox/fixtures/*.json           one request/response pair per route, shared by Python and JS tests
plugins/bos/mailbox/module/register.js        Claude Code plugin module
plugins/bos/mailbox/module/test/*.test.mjs    node --test with fakehost.mjs
plugins/bos/hooks/hooks.json                  + "modules": ["../mailbox/module/register.js"] (path relative to hooks/)
plugins/bos/skills/local-mailbox/SKILL.md     new
plugins/bos/skills/codex-peer/SKILL.md        rewritten on mailbox
scripts/test-mailbox                          runs unittest + node --test
```

## Routes (decided; fixtures mirror these)

TCP `127.0.0.1:<port>` (guarded, Claude module), all `POST` JSON unless noted:
- `/m/register` `{session_id, harness:"claude-code", cwd, module_version, protocol, load_id, title?}` → `{name, mailbox_bin, protocol, server_version}`; 409 `{error, max_protocol}` if `protocol > PROTOCOL`.
- `/m/heartbeat` `{session_id, load_id, seq}` → `{}`; 404 if unknown.
- `/m/event` `{session_id, load_id, seq, type: "turn-start"|"turn-end"|"dialog-open"|"dialog-closed"|"title", turn_id?, title?}`.
- `/m/delivery` `{session_id, load_id, seq, message_id, fate: "taken"|"refused"|"held", reason?}`.
- `/m/send` `{session_id, to, text, kind: "message"|"reply", now?}` → `{message_id, note?}`; 4xx `{error}`.
- `/m/name` `{session_id, ref?, name}`; `/m/tag` `{session_id, ref?, tags}`; `GET /m/sessions`; `/m/end` `{session_id}`.

Unix socket: `GET /status`, `GET /sessions`, `POST /send {to, text, now?}`, `POST /name {ref, name}`, `POST /tag {ref, tags}`, `GET /stream/<session_id>` (NDJSON), `POST /mcp`, `POST /hook/codex {event, thread_id, cwd, pid}`, `POST /shutdown`.

Stream items: `{"type":"ping"}`, `{"type":"message","id","kind","from":{"name","harness"},"text"}`.

---

### Task 1: Names and state files

**Files:** Create `localmail/__init__.py`, `paths.py`, `names.py`, `bin/mailbox` (stub `--version`), `scripts/test-mailbox`; Test `tests/test_names.py`.

**Interfaces — Produces:**
- `paths.state_dir() -> Path`, `paths.atomic_write(path: Path, data: bytes, fsync: bool=False) -> None` (mode 0600), `paths.read_json(path: Path, default) -> Any`
- `names.provisional_name(cwd: str, branch: Optional[str]) -> str`, `names.slug(title: str) -> str`, `names.check_name(name: str) -> Optional[str]` (error text or None), `names.short_code(session_id: str, taken: Set[str]) -> str`

- [ ] **Step 1: Write the failing tests** in `tests/test_names.py`:
  `provisional_name("/a/b/reels","main")=="reels-main"`; `("/a/reels", None)=="reels"`; `("/a/x:y@z", "f/g")=="x-y-z-f-g"`; `("/", None)=="session"`; `slug("Ревью PR #12 — final!")=="ревью-pr-12-final"`; `len(slug("a"*80))<=32` and a cut at a `-` in the second half when one exists; `check_name("ok-name") is None`; `check_name("a b")`, `check_name("a@b")`, `check_name("x"*65)` all non-None; `short_code(id, set())` is ≥5 lowercase Crockford base32 chars and stable; with the 5-char code in `taken` it returns a longer one; `atomic_write` leaves mode 0600 and no temp file. **RF5:** a Cyrillic folder `"/x/проект"` → `"проект"`.
- [ ] **Step 2:** `scripts/test-mailbox` → FAIL (module missing).
- [ ] **Step 3:** Implement. Short code = SHA-256 of the lowercased id, Crockford base32 (`0123456789abcdefghjkmnpqrstvwxyz`), take 5 chars, grow by 1 while in `taken`.
- [ ] **Step 4:** `scripts/test-mailbox` → PASS.
- [ ] **Step 5:** Commit `feat(mailbox): names and state files`.

### Task 2: Registry

**Files:** Create `registry.py`; Test `tests/test_registry.py`.

**Interfaces — Consumes:** Task 1. **Produces:**
- `Session` fields: `id, harness ("claude-code"|"codex"|"codex-hooked"), cwd, branch, name, aliases: List[str], explicit: bool, tags: Dict[str,str], title, load_id, last_seen: float, ended: bool, activity ("running"|"waiting"|"idle"), pid: Optional[int], short`
- `Registry(state_dir: Path, clock=time.time, git_branch=fn)`: `register(id, harness, cwd, load_id=None, title=None, pid=None) -> Session`, `touch(id)`, `end(id)`, `rename(ref, new) -> Session` (raises `NameError_` with text), `set_title(id, title)`, `tag(ref, tags)`, `resolve(ref) -> Session` (raises `LookupError_` listing live names), `live() -> List[Session]`, `is_live(s) -> bool`, `set_activity(id, activity)`, `prune()`.

- [ ] **Step 1: Failing tests:** collision gets `-2`, `-3`; name survives restart by id (new `Registry` on same dir); ended session's name is not given to a new session while saved for the old id unless the new one registers after the old is pruned; rename to a live name or alias fails; title sets slug name and keeps old as alias (≤16), but not when `explicit`; resolution order id → name → alias → id prefix ≥6 → short code; ambiguous prefix fails listing candidates; offline after 15 s (fake clock); `codex-hooked` stays live without heartbeat while `pid` alive (inject `pid_alive` fn) and ends when pid gone on `prune()`; tags ≤ 8 enforced.
- [ ] **Step 2:** run → FAIL. **Step 3:** implement; persist `names.json` `{id: {name, aliases, explicit, tags}}` on every change. **Step 4:** PASS. **Step 5:** commit `feat(mailbox): session registry`.

### Task 3: Messages, reply rule, queues

**Files:** Create `messages.py`, `frames.py`; Test `tests/test_messages.py`.

**Interfaces — Consumes:** Task 2. **Produces:**
- `MessageStore(registry, state_dir)`: `send(sender: Party, to_ref: str, text: str, kind: str) -> Tuple[Message, Optional[str]]` (note), raises `SendError` (text); `next(session_id, timeout) -> Optional[Message]`; `requeue_front(msg)`; `report(session_id, message_id, fate, reason=None)`; `drop_for(session_id, reason)`; `load()`.
- `Party(id: Optional[str], name: str, harness: str)`; CLI sender `Party(None, "mailbox", "cli")`.
- `Message` fields `id, sender: Party, to_id, kind, text, state ("queued"|"at-session"|"taken"|"refused"|"removed"), reason`.
- `frames.frame_message(sender_shown, text) -> str`, `frames.frame_reply(sender_shown, text) -> str`, constants `EMPTY_ANSWER, MERGED_NOTICE, BUSY_NOTE, WAITING_NOTE, HOOKED_REFUSAL` (exact copy from Global Constraints).

- [ ] **Step 1: Failing tests:** reply accepted only when owed and decrements; reply-to-reply, second reply, unprompted reply, reply to CLI all fail; self-send fails; empty text fails; unknown/ambiguous/offline target fails with live names; send to `codex-hooked` fails with `HOOKED_REFUSAL`; busy/waiting notes returned; queue order FIFO; `requeue_front` puts back first; `end` drops queue and marks `removed` with reason; persisted queue reloads under same ids (**RF1** server side: reload then `next` yields the same id once; reporting `taken` twice is idempotent).
- [ ] **Step 2–5:** run FAIL → implement (persist `sessions/<id>.json` with fsync) → PASS → commit `feat(mailbox): messages and reply rule`.

### Task 4: Server process

**Files:** Create `guard.py`, `server.py`, `client.py`; Test `tests/test_guard.py`, `tests/test_server.py`, fixtures for every route.

**Interfaces — Consumes:** Tasks 1–3. **Produces:** `server.run(state_dir, log: bool)`, `server.detach(state_dir) -> int pid`, `client.call(method, path, body=None, state_dir=None) -> dict`, `client.ensure_running(state_dir=None)`, `client.stream(session_id) -> Iterator[dict]`; `daemon.json` `{port, pid, version, protocol}`.

- [ ] **Step 1: Failing tests:**
  - guard: wrong Host → 403, any Origin → 403, bad/missing token → 401, good → pass (constant-time compare).
  - server (spawned on a temp `MAILBOX_HOME`): files exist with 0600 and `daemon.json` written after listeners; second `run` exits "already running"; stale socket removed; socket path too long → clear error; body > 1 MiB → 413; `protocol` > PROTOCOL → 409 with `max_protocol`; register→send (CLI)→stream yields message→`/m/delivery taken`; stream pings within 10 s; failed stream write requeues; shutdown removes `daemon.json` and socket; `detach` returns and server answers `/status`; restart with a queued message re-hands it once (**RF1**).
  - every fixture in `fixtures/` decodes and is used by at least one test.
- [ ] **Step 2–5:** FAIL → implement with `http.server.ThreadingHTTPServer` (TCP) and a `socketserver.UnixStreamServer`-based HTTP server (Unix); 10 s tick thread for prune; log capped → PASS → commit `feat(mailbox): local server`.

### Task 5: CLI

**Files:** Create `cli.py`, fill `bin/mailbox`; Test `tests/test_server.py::CliTests`.

**Interfaces — Produces:** subcommands `ls [-l] [--tag k=v]`, `send <name> <text…> [--now]`, `name <ref> <new>`, `tag <ref> k=v…`, `status`, `daemon [--detach|stop|--log]`, `stream <id>`, `mcp`, `hook codex <event>`, `setup claude-code|codex [--remove]`, `autostart on|off`, `doctor`, `selftest [--live]`, `--version`.

- [ ] **Step 1: Failing tests:** `send` to a fake registered session prints `queued for <name> (<id>)`; unknown name exits 1 with live names; `ls -l` columns NAME, HARNESS, ACTIVITY, FOLDER, TITLE, TAGS; any client command starts the server when absent (`ensure_running`).
- [ ] **Step 2–5:** FAIL → implement → PASS → commit `feat(mailbox): cli`.

### Task 6: Claude Code plugin module

**Files:** Create `module/register.js`, `module/test/fakehost.mjs`, `module/test/register.test.mjs`; Modify `plugins/bos/hooks/hooks.json` (add `"modules"`).

Before writing: load the `plugin-authoring` skill and check the `$` host calls used here exist on Claude Code 2.1.337: `prompt.submit`, `tool.register`, `process.spawn`, `http.fetch`, `ui.status`, hooks `session.start`, `session.end`, `turn.start`, `turn.complete`, `tool.call`. If one is missing, stop and report.

**Interfaces — Consumes:** Task 4 TCP routes, `mailbox stream`. **Produces:** `export function register(on)`; tools `sessions|send|name|tag`.

- [ ] **Step 1: Failing tests** (fake host, controllable clock): register on `session.start`; server unreachable → spawns `mailbox daemon --detach` then registers; 409 → retries with `max_protocol`; heartbeat 404 → re-register; stream restart after 3 s; two stream messages → second `prompt.submit` only after first resolves (**RF2**); refusal lets next go; turn whose text equals our frame → reply sent at `turn.complete` with the answer; empty answer → `EMPTY_ANSWER`; turn text containing frame plus other text → no reply, sender gets `MERGED_NOTICE` (**RF3**); `send` tool to the same sender during the turn counts as reply, nothing at turn end; turn started by a reply sends nothing; text starting with `/` gets U+200B prepended; `session.end` with reason `clear`/`resume` ends old id and registers new at next heartbeat; same message id handed twice → submitted once (**RF1**); unconfirmed delivery reports (≤64) resent after re-register; `ui.status` shows the session name, or `mailbox not reachable`; a title change (`/rename` or generated) posts `/m/event` type `title`.
- [ ] **Step 2:** `node --test plugins/bos/mailbox/module/test` → FAIL. **Step 3:** implement. **Step 4:** PASS (add to `scripts/test-mailbox`). **Step 5:** commit `feat(mailbox): claude code module`.

### Task 7: WebSocket client and fake Codex app-server

**Files:** Create `ws.py`, `tests/fakecodex.py`; Test `tests/test_ws.py`.

**Interfaces — Produces:** `ws.connect_unix(path: str) -> WS` with `send_json(obj)`, `recv_json(timeout) -> dict`, `close()`; handles masking, ping/pong, fragmented text frames, close frames. `fakecodex.FakeCodex(sock_path)`: scriptable threads, `thread/loaded/list`, `thread/resume` (fails for no-history threads), `turn/start` (joins running turn if busy), `turn/steer`, notifications `turn/started|turn/completed|thread/status/changed|thread/closed`, item `userMessage` with `clientUserMessageId`, agent messages with `phase` commentary/final.

- [ ] **Step 1: Failing tests:** handshake with Sec-WebSocket-Accept check; JSON round trip; server ping answered; fragmented message reassembled.
- [ ] **Step 2–5:** FAIL → implement → PASS → commit `feat(mailbox): websocket client and fake codex`.

### Task 8: Codex adapter

**Files:** Create `codex.py`; Modify `server.py` (start adapter thread); Test `tests/test_codex.py`.

**Interfaces — Consumes:** Tasks 3, 7. **Produces:** `CodexAdapter(registry, store, socket_path)`: `run()`, `stop()`.

- [ ] **Step 1: Failing tests** against `FakeCodex`: follows loaded threads and registers them (`harness="codex"`, cwd from resume); fresh thread retried and registered after first prompt; delivery waits while thread busy, then `turn/start` with `clientUserMessageId="mailbox-message-<id>"`; take confirmed by matching `userMessage`; reply = last non-commentary agent message, blank → `EMPTY_ANSWER`; no reply for reply/CLI/MCP-answered; a turn not started by us is never claimed (**RF3**); unsubscribes after 30 s free and re-subscribes for a delivery; thread name from `thread/resume` / `thread/name/updated` → `set_title`; `thread/closed` ends session; reconnect after socket loss; `--now` uses `turn/steer` with `expectedTurnId`.
- [ ] **Step 2–5:** FAIL → implement → PASS → commit `feat(mailbox): codex adapter`.

### Task 9: Codex MCP and hook-registered Codex

**Files:** Create `mcp.py`; Modify `server.py` (`/mcp`, `/hook/codex`), `cli.py` (`mcp`, `hook codex`); Test `tests/test_mcp.py`.

**Interfaces — Produces:** MCP revision `2025-06-18`, streamable HTTP without sessions, one JSON-RPC message per POST; tools `sessions`, `send {to, text}`, `name {name}`, `tag {tags}`; caller from `params._meta.threadId` (followed daemon thread or live `codex-hooked`). `mailbox mcp` stdio bridge answers `initialize`, `tools/list`, `ping` itself. `mailbox hook codex <event>` reads the hook JSON on stdin, posts `{event, thread_id, cwd, pid}`; events `SessionStart`, `UserPromptSubmit`, `Stop`, `SessionEnd`.

- [ ] **Step 1: Failing tests:** `tools/list` returns four tools; `send` from a followed thread delivers and marks the thread's pending reply as answered; unknown `threadId` → JSON-RPC error; hook `SessionStart` registers `codex-hooked`, live while pid alive, ended when pid gone; hooks for a thread already followed by the adapter only update activity.
- [ ] **Step 2–5:** FAIL → implement → PASS → commit `feat(mailbox): codex mcp and hooks`.

### Task 10: Setup, autostart, doctor, updates

**Files:** Create `setup.py`; Modify `cli.py`, `server.py` (re-exec); Test `tests/test_setup.py`.

**Interfaces — Produces:** `setup_codex(codex_home: Path, remove: bool)`, `install_wrapper(bin_dir: Path)`, `autostart(on: bool)`, `doctor() -> List[Check]`.

- [ ] **Step 1: Failing tests** (temp homes): `setup codex` adds `[mcp_servers.mailbox]` with `command = "<home>/.local/bin/mailbox"`, `args = ["mcp"]`, `default_tools_approval_mode = "approve"`, keeps other content and file mode, replaces our table in place on rerun, `--remove` removes only ours; validation: after writing run `codex mcp list` (injectable) and restore the backup if it fails; `hooks.json` gets our four entries appended without reordering others, `--remove` removes only ours; wrapper `~/.local/bin/mailbox` execs the newest `bos` copy (`~/.claude/plugins/cache/beware-of-skills/bos/*/bin/mailbox` by version, falling back to the repo checkout); plist `local.mailbox` with `RunAtLoad`, `KeepAlive {SuccessfulExit: false}`, program = wrapper `daemon --log`; doctor reports each check from the spec plus version mismatch; server receiving `/m/register` with `module_version` newer than its own persists queues and re-execs through the wrapper, and the queued message is still delivered after (**RF4**).
- [ ] **Step 2–5:** FAIL → implement → PASS → commit `feat(mailbox): setup, autostart, doctor, updates`.

### Task 11: Live regression suite in agterm

**Files:** Create `selftest.py`; Modify `cli.py`.

**Interfaces — Consumes:** everything; `agtermctl`. **Produces:** `mailbox selftest --live [--keep]` → exit 0 only if all scenarios pass; report at `~/.local/state/mailbox/selftest/<timestamp>.md`.

- [ ] **Step 1:** Implement scenarios exactly as listed in the spec's Testing section, plus: two quick messages → two replies (RF2); Cyrillic folder name (RF5); plugin version bump re-exec (RF4); side by side with Lararium when `lar` is present (a lar message and a mailbox message to the same Claude → each sender gets only its own answer or the merged notice). Each scenario: create panes in a dedicated workspace `mailbox-selftest`, start `claude` / `codex --dangerously-bypass-approvals-and-sandbox` (daemon) / `codex -c x=y` (in-terminal), poll `mailbox ls` and session screens with timeouts (≤ 120 s per scenario), assert, record. Always close the workspace unless `--keep`.
- [ ] **Step 2:** Run `mailbox selftest --live` on Igor's Mac → all PASS (fix in the owning task otherwise).
- [ ] **Step 3:** Commit `feat(mailbox): live regression suite`.

### Task 12: Skills, docs, release

**Files:** Create `skills/local-mailbox/SKILL.md`; Rewrite `skills/codex-peer/SKILL.md` on `mailbox` (start Codex on daemon, names via `mailbox name`, reply rule, merged notice); Modify `README.md`, `.codex-plugin/plugin.json` if it lists skills.

- [ ] **Step 1:** Write skills; `codex-peer` keeps its triggers and its "Used by" list.
- [ ] **Step 2:** `scripts/test-mailbox` → PASS; open PR, `gh pr merge --squash`.
- [ ] **Step 3:** `claude plugin marketplace update beware-of-skills && claude plugin update bos@beware-of-skills`; Codex: `codex plugin add bos@beware-of-skills` from the updated checkout.

### Task 13: Install and prove on both Macs

- [ ] **Step 1:** Igor's Mac: `mailbox setup codex`, `mailbox autostart on`, `mailbox doctor` all green; `lar machine setup codex --remove`; `mailbox selftest --live` PASS.
- [ ] **Step 2:** Dasha's MacBook (`ssh mbp`, don't disturb her sessions): update bos, same setup, `mailbox selftest --live` PASS. If a prompt needs her, stop and report.

### Task 14: Switch over and clean up

- [ ] **Step 1:** Dependents via PRs (squash merge): reels `reels-plan` (+ mentions in `reels-sync`, `engine/sync.sh`); `~` repo flows `obs-investigate` / `bff-investigate` step texts and `~/.claude/skills/pdfworker-contribute` (commit only these files; never `--autostash` in `~`); agents-workflows `flow-author` example. All say `bos:codex-peer` / `mailbox`, none say `lar`.
- [ ] **Step 2:** `~/.claude/CLAUDE.md`: add section "Agent messaging on this Mac: use `mailbox` (bos `local-mailbox` / `codex-peer` skills). `lar` only for cross-person rooms."
- [ ] **Step 3:** Dasha's MacBook: remove Lararium (`lar machine setup codex --remove`, Claude plugin `lararium@lararium-local`, LaunchAgent `com.airslate.lararium`, binary, `~/.lararium`); keep `local.codex-daemon`.
- [ ] **Step 4:** Docs in `~/pets/life/home-infrastructure`: new `tools/local-mailbox.md`; update `tools/lararium.md` (rooms only), `tools/codex-daemon.md`, `tools/agterm-utils.md`, `devices/darias-macbook-pro.md`, `research/lararium-alternatives.md`, `README.md` index.
- [ ] **Step 5:** Final `mailbox selftest --live` on both Macs → PASS; run one real `codex-peer` exchange from a flows step.
