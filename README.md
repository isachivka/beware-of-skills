# beware-of-skills

Claude Code and Codex CLI skills for working with many agent sessions at once.

They exist because I run several Claude Code and Codex sessions side by side in
[agterm](https://github.com/umputun/agterm) all day, and the seams between them — restarts,
forks, hand-offs, reviews, memory rot — needed tooling. Installs as a plugin into Claude Code
and Codex CLI.

| Skill                             | One line                                                                                     |
| --------------------------------- | -------------------------------------------------------------------------------------------- |
| [agent-pm](#agent-pm)             | Claude as a manager that only delegates: a fleet of worker sessions, briefs, gates, recovery  |
| [local-mailbox](#local-mailbox)   | Messages between Claude Code and Codex sessions on this Mac, with names and replies          |
| [codex-peer](#codex-peer)         | Ask the Codex in the other pane of an agterm split, through the local mailbox                 |
| [agterm-backup](#agterm-backup)   | Reboot the Mac, get every running Claude/Codex session back resumed in its pane              |
| [agterm-fork](#agterm-fork)       | Fork a live session into a sibling with the whole conversation                               |
| [agterm-split-prs](#agterm-split-prs) | Hand each PR a session holds to a sibling session of its own, worktree and brief included   |
| [agterm-relaunch](#agterm-relaunch) | Relaunch every running Claude one by one, resumed with its flags, checked at each step       |
| [agterm-archive](#agterm-archive) | Park a whole workspace on disk, restore it later with every agent resumed                   |
| [memory-review](#memory-review)   | Turn an agent's memory pile into one annotatable document, apply your verdicts safely       |
| [revdiff-ru](#revdiff-ru)         | Code review with everything but the code translated to Russian, line numbers intact         |
| [decomment](#decomment)           | Strip the comments an agent left that just restate the code                                 |
| [cleanup](#cleanup)               | Tidy up after yourself and close your own agterm session                                     |
| [agterm-ask](#agterm-ask)         | Ask a decision as a rich HTML page in an agterm overlay instead of AskUserQuestion           |
| [codex-proxy](#codex-proxy) (bosp) | An OpenAI-compatible localhost endpoint that runs on your ChatGPT/Codex subscription        |
| [yt-dub](#yt-dub) (bosp)          | Yandex Russian voice-over for a YouTube video of any length, muxed in, optionally into Plex  |

Requirements vary by skill and are listed per skill below; the agterm ones need
[agterm](https://github.com/umputun/agterm) on macOS, the review ones need
[revdiff](https://github.com/umputun/revdiff).

## Installation

This repo is a Claude Code plugin marketplace. The plugin you want is **bos**; a second one,
**bosp**, holds personal integrations — [codex-proxy](#codex-proxy) and [yt-dub](#yt-dub).

```
/plugin marketplace add isachivka/beware-of-skills
/plugin install bos@beware-of-skills
```

Skills then invoke as `/bos:<skill>`, e.g. `/bos:agent-pm`. `/plugin update` keeps them current.

The plugin's `bin/` (`agterm-backup`, `agterm-fork`, `agterm-relaunch`, `agterm-archive`,
`agterm-ask`) is on `PATH` inside a Claude Code session, so those commands run by name. The
`install` subcommands that add agterm palette entries write wrappers to `~/.local/bin`; a wrapper
resolves the newest copy in the plugin cache at call time, so it survives `/plugin update`.

### Codex

The same two plugins ship a Codex manifest (`.codex-plugin/plugin.json`) and a Codex marketplace
(`.agents/plugins/marketplace.json`), so Codex CLI can install them from a local clone:

```
git clone https://github.com/isachivka/beware-of-skills.git
codex plugin marketplace add ./beware-of-skills
codex plugin add bos@beware-of-skills
```

Codex copies the plugin into its own cache on install, so after editing or adding a skill in the
clone, re-run `codex plugin add bos@beware-of-skills` and start a new thread to pick it up.

## Mailbox

The `bos` plugin ships the `mailbox` command (on `PATH` in Claude Code sessions). Install:

```
mailbox setup            # install the `mailbox` wrapper into ~/.local/bin
mailbox setup claude-code  # check the bos plugin is installed (the Claude module ships inside bos)
mailbox setup codex      # Codex: hooks and the MCP server `mailbox`
mailbox autostart on     # start the server at login
mailbox doctor           # check everything
```

Tests: `scripts/test-mailbox` (unit), `mailbox selftest --live` (real Claude Code and Codex, inside agterm).

## Skills — `bos`

### agent-pm

Turns Claude into a **manager that does nothing itself** — it orchestrates a fleet of full Claude Code instances running in [agterm](https://github.com/umputun/agterm) sessions: one worker per repo/role, delegation with briefs, a 5-minute check loop, PM-held gates (plan/PR review, prod actions), and battle-tested recovery playbooks for degraded workers.

Born from a real production day: a frontend redesign shipped through 3 feedback iterations, a public buglash, a cross-repo fix, and an A/B experiment launch — all driven by one PM agent supervising 4 worker agents.

**Requires:** the `agterm` skill (all terminal mechanics are delegated to it) and a `claude_yolo` alias (claude with permission checks bypassed).

**Triggers:** "you are the manager", "you are the PM", "orchestrate the agents", "spin up workers", "agent-pm"

**Example:**

> *You:* You are the manager for document-restoration. You do nothing by hand — you only brief the agents through agterm and check their work.
> *Claude:* *(maps the sessions, asks who is who, and starts running the show)*

### local-mailbox

Sessions of Claude Code and Codex on one Mac message each other through a local server. Tools:
`mcp__bos__mailbox_sessions` / `_send` / `_name` / `_tag` in Claude, `sessions` / `send` / `name` /
`tag` of the MCP server `mailbox` in Codex, and the `mailbox` CLI. The skill covers names, the reply
rule (the last words of a turn go back by themselves; never answer a reply), the busy and merged
notices, and troubleshooting with `mailbox doctor` / `mailbox ls`. `lar` is for rooms across
different people only.

**Triggers:** `/bos:local-mailbox`, "message another session", "who is running on this machine".

### codex-peer

Lets Claude talk to a Codex agent in the right pane of the same agterm split through the local
mailbox: it starts Codex there if needed, names both sessions `peer-<8 chars of AGTERM_SESSION_ID>-claude`
/ `-codex`, sends a question or a review request, and takes the answer when it arrives as a message.
Claude stays the only writer.

**Requires:** agterm and the mailbox set up (`mailbox setup`, `mailbox setup codex`; `mailbox doctor`
shows the Codex daemon). A Codex started with `-c` overrides or `--no-daemon` runs its own server and
cannot receive messages.

**Triggers:** `/bos:codex-peer`, "agree it with Codex", "ask the codex in the other pane".

**Why a skill on top of the mailbox:** the mailbox only carries the messages. The skill holds the
procedure every caller would otherwise repeat: start Codex on the daemon (no `-c`), the naming scheme,
the first prompt that tells Codex its name, what to do when Codex is missing or unreachable, and the
reply rule — Codex answers with its turn's last message, never with `send`, and Claude sends no
"ok"/"thanks" — without which the two answer each other forever.

**Used by:** `reels-plan` (reels), the flows `obs-investigate` / `bff-investigate` steps, and the
`pdfworker-contribute` skill. Replaces the removed `peer-chat`.

### agterm-backup

Reboot your Mac (for a macOS or [agterm](https://github.com/umputun/agterm) update) **without losing your running Claude Code sessions** — every one comes back **resumed** (`claude --resume <id>`) in its original pane.

agterm already rebuilds the session tree on restart, but it re-runs `claude` *fresh*. This skill closes that gap: a Claude Code hook records each pane's live session id, and after a restart it types `claude --resume <id>` into each restored shell.

Wire the capture hook once:

```bash
agterm-backup install
```

**Paths:**
- Skill files: `plugins/bos/skills/agterm-backup/` — `agterm-backup` (CLI), `capture.py` (the hook), `SKILL.md`. `install` also symlinks the CLI into `~/.local/bin`.
- Hook: `install` adds `capture.py` to `SessionStart` / `UserPromptSubmit` / `PreToolUse` / `Stop` in `~/.claude/settings.json` (it backs the file up to `settings.json.agterm-backup.bak` first and merges — your existing hooks are preserved), and lists `claude` and `codex` in agterm's `restore-denylist.conf` so a restored pane comes back as a plain shell to type into.
- State: `~/.agterm-backup/` — `live/<pane>-<role>.json` (per-pane hook captures) with a `.history.jsonl` journal next to each, `snapshots/` (timestamped backups), `snapshot.json` (latest).

**How it works:**
- Every pane's `AGTERM_SESSION_ID` is stable across a restart (agterm restores the tree keyed by persisted UUIDs), so it's the join key.
- A running claude session's id isn't readable from outside — the hook receives the exact `session_id` on stdin and maps it to the pane. Claude Code re-reads hooks per event, so a freshly-installed hook even captures already-running sessions on their next activity.
- The hook also records the agent's real cwd, so a session that moved into a git worktree is resumed there (`cd <dir> && claude --resume …`).
- A pane made by `agterm-fork` runs `claude --resume <parent> --fork-session`, so its argv names the parent. The hook records the parent as `fork_of`; a fork that never got a prompt has no transcript yet and is restored as a fresh fork of the parent, marked `[unused fork of …]` in the plan.
- One-shot bonus: `snap --harvest` reads a `Session ID:` line from a pane's `/status` scrollback (validated against a real transcript) to capture sessions that were running before the hook existed.

**Reboot workflow:**

```bash
agterm-backup status            # who's captured
agterm-backup snap --harvest    # freeze the map (before reboot)
# ...reboot / update agterm...
agterm-backup restore --dry-run # review
agterm-backup restore           # type `claude --resume <id>` into each restored pane
```

`restore` skips panes that aren't present or already have claude running, so it's safe to run twice. Preserved flags (e.g. `--dangerously-skip-permissions`) are re-applied on resume. `agterm-backup timer install` puts `snap` on a launchd schedule (every 15 minutes by default).

**Requires:** [agterm](https://github.com/umputun/agterm) (`agtermctl` on PATH) and Claude Code. macOS.

**Triggers:** `agterm-backup`, "reboot without losing sessions", "resume claude after restart", "capture running claude sessions".

Both agents are covered: Codex fires the same hook events with the same payload, so
`install` wires the one capture hook into `~/.claude/settings.json` and
`~/.codex/config.toml`. Codex asks you to trust changed hooks on its next start — pick
"Trust all and continue" once, or the hook never fires.

### memory-review

Turns an agent memory directory into one reviewable document, collects a verdict on every
entry from you, and applies them safely.

Memory rots quietly. A fact is written once, stays true for a month, then keeps being read
for a year — nothing fails, the agent just acts on something that stopped being true. This
walks the whole pile in one sitting: assemble every memory into a single annotatable file
(optionally translated for faster reading), collect your verdicts through
[revdiff](https://github.com/umputun/revdiff), verify the conditional ones against the
actual code before acting, then delete, keep, tag or move — and repair the index and the
wiki-links that deleting just broke.

Snapshots into version control before it deletes anything, and checks that the snapshot
really landed rather than assuming your home directory is versioned.

**Requires:** Claude Code. The review step assumes the `revdiff` skill; any annotation tool
works if you can get line-numbered notes back.

**Triggers:** "memory review", "clean up my memory", "review my memories", "prune memory",
"audit memory", memories look stale or contradict the code.

### revdiff-ru

A wrapper over `/revdiff:revdiff` for people who would rather read the review in Russian.
Translates everything that isn't code — comments, docstrings, markdown prose, commit and PR
text — then opens the normal revdiff TUI on the translated copy.

The hard part is line numbering: the translated copy has to be line-for-line congruent with
the original — same total line count, no wrapping of long Russian sentences — so an annotation on `file:line` still points at the real line in the working tree.
Translation happens in subagents (the raw text never enters the main context) and lands in `/tmp`,
which revdiff opens via `--only`; the working tree is never touched, and fixes go to the originals.

Not `--stdin`: the revdiff launcher starts the TUI in a terminal overlay that doesn't inherit
stdin, so a piped patch dies with `--stdin requires piped or redirected input`.

String literals stay in English on purpose — they're code, and translating them changes behavior.

**Triggers:** `/revdiff-ru`, "review this diff in Russian", "translate the diff and open
revdiff".

### agterm-fork

Forks the agent running in an agterm pane — Claude Code or Codex — into a sibling session:
same workspace, same launch flags, the whole conversation resumed under a fresh session id
(`claude --resume <id> --fork-session`, or `codex fork <id>`). The fork waits at its prompt — you open it and say
what it should do — and the original session carries on untouched.

```bash
agterm-fork                # fork the current pane
agterm-fork <pane-id> [left|right]   # fork any pane (what the palette entry calls)
agterm-fork --dry-run      # print the plan, create nothing
agterm-fork install        # add "Fork session" to agterm's command palette (cmd+ctrl+a>f)
agterm-fork uninstall
```

`install` writes a wrapper to `~/.local/bin` and a managed block in `keymap.conf`, so you
can fork whatever session the cursor is on without going through Claude at all. The wrapper
resolves the newest installed copy of the skill at call time — plugin cache paths carry a
commit sha and would otherwise break on every update.

A resumed claude first asks whether to replay the full session or just a summary; the fork
answers "full session" for you, after waiting out the boot.

Works only inside agterm, and only alongside `agterm-backup`: a session cannot know its own
claude id, so it is read from the live record that skill's hook writes. Forking a fork that was
never used forks its parent instead, since the untouched fork has no transcript of its own.

**Triggers:** `/bos:agterm-fork`, "fork this session", "continue this in a sibling tab".

### agterm-split-prs

One conversation ends up holding several PRs — an init across three repos, a fix and its
follow-up — and anything per-PR (a flows run bound to the session, a review) wants one PR per
session. This skill splits them out: a sibling session per PR, right after the current one, each
in a worktree on the PR's branch, each running a fresh agent launched with this session's flags
and a brief written from the conversation (what the PR does, what was decided, what is still
open, what needs your go). The main checkout is never switched. The original session lets go of
those PRs.

```
/bos:agterm-split-prs                     # every open PR in the conversation
/bos:agterm-split-prs --flow ext-pr       # and start a flows run bound to each new session
```

Needs [agterm](https://github.com/umputun/agterm) and `gh`.

**Triggers:** `/bos:agterm-split-prs`, "a session per PR", "split the PRs into sessions".

### agterm-relaunch

Relaunches the Claude Code sessions running in agterm without losing a conversation, one pane
at a time, so they pick up what they only read at startup — a new binary, `settings.json` env,
MCP servers. Enter goes on `/restart` only when the slash menu highlights claude's built-in
(a skill or a leftover entry with "restart" in its name can rank above it); otherwise claude is
exited with Ctrl+C and resumed with `--resume <id>` and its original flags, after checking that
the printed id and the folder are the expected ones. Every step is read back from the screen and
the first anomaly stops the whole run.

```bash
agterm-relaunch --dry-run   # plan per pane (built-in or exit + resume, folder, id); types nothing
agterm-relaunch             # relaunch pane by pane (skips mid-turn panes; --busy to include them)
agterm-relaunch --hard      # always exit + resume, never the built-in /restart
agterm-relaunch install     # add "Relaunch claude sessions" to the palette (cmd+ctrl+a>c)
```

Skipped and reported: a draft in the input box, a conversation that belongs to another folder
than the pane's, background work that Ctrl+C would stop. From inside a Claude session it only
prints the plan unless given `--yes`; a second run within 10 minutes is refused without
`--force`. The palette entry runs in an overlay on the current session and stays open with the
report.

**Triggers:** `/bos:agterm-relaunch`, "restart all claude sessions".

### agterm-archive

Parks a whole workspace on disk. Snapshots every session — order, names, cwds, splits with
their ratios, and each pane's agent session id and launch flags — then closes the
workspace. Later, `restore` recreates the whole thing and resumes every agent (Claude Code
or Codex) where it left off.

```bash
agterm-archive archive beware-of-skills   # a whole workspace
agterm-archive session                    # just one session out of it
agterm-archive list
agterm-archive restore beware-of-skills
agterm-archive install    # palette: Archive workspace (cmd+ctrl+a>a), Archive session (cmd+ctrl+a>s),
                          #          Restore archive (cmd+ctrl+a>r)
```

A single session can be parked on its own — it remembers which workspace it came from and
goes back there, recreating the workspace if it is gone. The restore entry lists both kinds
in agterm's native fuzzy picker, so parking and un-parking never needs a Claude session at
all. A name already in the archive is saved as `<name>_1`, `_2`, … (`--force` overwrites);
`--keep` snapshots without closing. An `agterm-fork` pane that was never used is archived with
its parent's id and comes back as a fresh fork of the parent.

Archives live in `~/.agterm-backup/archives/`, the run log in `~/.agterm-backup/archive.log`.
Session ids come from the `agterm-backup` hook; without it an agent pane comes back as a shell.

For projects that are done for now but not done for good, and shouldn't sit in your sidebar
in the meantime. Complements `agterm-backup` rather than overlapping it: backup covers what
is open across a restart, archive covers what you deliberately closed. Non-claude panes come
back as shells in the right directory — a snapshot is not a checkpoint.

**Triggers:** `/bos:agterm-archive`, "archive this workspace", "bring the workspace back from the archive".

### decomment

Strips the noise comments an AI agent left on a branch: the ones that restate the line below
them, and the ones that narrate the change as a story — "previously this used X", "added
after the incident". Git already holds the history and the code already holds the present.

```bash
/bos:decomment            # everything this branch added
/bos:decomment src/api    # or a narrower scope
```

Scoped to comments the branch itself added, so nobody's older notes get swept up. Comments
the toolchain reads (`eslint-disable`, `@ts-expect-error`, `# noqa`, pragmas) are code in
disguise and stay; so do traps, invariants, and any number someone actually measured. A comment is not atomic either: where an
agent welded one useful sentence to one worthless one, it trims to the survivor instead of
keeping the pair. It proposes the list first — cut, trim, keep, plus what it nearly cut and
kept, which is where you correct its taste.

**Triggers:** `/bos:decomment`, "remove the pointless comments", "the agent commented every
line".

### agterm-ask

Replaces AskUserQuestion inside agterm. The agent writes an
HTML fragment with one section per option (how it works, pros and cons, mermaid, charts, code,
a comparison table). `agterm-ask body.html --title "…"` serves it on 127.0.0.1 and opens it in
an overlay. The user picks an option, can add a comment, and the answer comes back as JSON on stdout:
exit 0 with `{"choice": [...], "note": "..."}`, either from Answer or when the page is closed
after picking (every change is saved as a draft), or exit 3 if it was closed with nothing picked. The page follows the terminal theme.
Exit 2 means the overlay did not open and exit 4 that another overlay is already open on the
session; either way the agent asks in plain chat. The page opens quietly with a desktop
notification; `--follow` brings it up at once when the user is waiting on the question. Run it in
the background: it blocks until the user answers.

Inside agterm a PreToolUse hook (`plugins/bos/hooks/hooks.json`) denies AskUserQuestion and points
the agent here; outside agterm it does nothing. To keep AskUserQuestion, set `"BOS_ASK_HOOK": "0"`
under `env` in `~/.claude/settings.json`. A plain yes/no is still asked in chat.

**Requires:** [agterm](https://github.com/umputun/agterm) (`agtermctl` on PATH), Python 3.

**Triggers:** any real decision inside agterm (`AGTERM_ENABLED=1`), `/bos:agterm-ask`, "explain
the options in a page".

### cleanup

`/bos:cleanup` — one line to the agent: "Clean up after yourself and close your session /agterm".
The agent stops what it started, removes its temporary files and closes its own agterm session.
Manual only (`disable-model-invocation`): the model never picks it up by itself.

## Skills — `bosp`

```
/plugin install bosp@beware-of-skills
```

### codex-proxy

An OpenAI-compatible endpoint on `http://127.0.0.1:8723/v1` that runs on the ChatGPT/Codex
subscription Codex CLI is logged in with, for apps that only take a Base URL, an API key and a
model id. Built for a dictation app's post-processing step: Russian speech with English terms
goes in, `git push в main` instead of «гит пуш в мейн» comes out, in about two seconds on
`gpt-6-luna`.

It translates `/v1/chat/completions` to the Responses API of `chatgpt.com/backend-api/codex`,
using the OAuth token from `~/.codex/auth.json`. When the token nears expiry it refreshes it and
writes the rotated tokens back, so codex itself stays logged in. A local key and a Host check keep
browser pages out.

```
codex-proxy install   # LaunchAgent, prints Base URL, key and default model
codex-proxy try "открой пиар на гитхабе"
codex-proxy status
```

Python 3 stdlib, macOS launchd, Codex CLI logged in with ChatGPT. This uses the subscription
outside the Codex client, and OpenAI may change that backend at any time.

**Triggers:** `/bosp:codex-proxy`, "use my Codex subscription in this app", "the app wants an
OpenAI key".

### yt-dub

A YouTube video with Yandex's Russian voice-over at any length, muxed into the best video YouTube
serves. Yandex refuses videos over 4 hours, so `yt-dub` cuts a 360p copy into parts under the
limit, serves them through a Cloudflare quick tunnel, has `vot-cli` translate each part by URL and
glues the audio back. The voice-over is mixed over the original sound; the original stays as a
second track. `--plex user@host:/dir` copies the result to a Plex server over SSH and rescans it.

```
yt-dub https://www.youtube.com/watch?v=...          # → ~/Downloads/<title> (RU).mp4
yt-dub URL --plex root@host:/media --ssh-key ~/.ssh/key
```

Each step is cached, so a failed run resumes. Needs yt-dlp, ffmpeg, cloudflared and node; YouTube
cookies come from a local browser (Arc supported).

**Triggers:** `/bosp:yt-dub`, "озвучь это видео на русском", "видео длиннее 4 часов", "закинь в
plex".

## Contributing

Got a skill idea that's equally unhinged? PRs welcome.

## License

MIT
