// Claude Code side of the local mailbox: a plugin module (`"modules"` in hooks/hooks.json).
//
// Registers the session with the local server over loopback TCP, receives messages through a
// spawned `mailbox stream` child, hands each one to Claude Code as a plugin prompt (one at a
// time), sends the turn's answer back as the reply, and serves the agent tools
// sessions / send / name / tag. Plain JavaScript, no build step: the host gives no Node APIs,
// everything outside goes through `$`.

export const PROTOCOL = 1
export const HEARTBEAT_MS = 5000
export const STREAM_RESTART_MS = 3000
export const MAX_REPORTS = 64
export const DETACH_TIMEOUT_MS = 20000
export const DETACH_BACKOFF_MS = 60000
export const TITLE_READ_MAX = 4 * 1024 * 1024

// Mirrors plugins/bos/mailbox/localmail/frames.py (exact wording).
export const EMPTY_ANSWER = '(the turn ended without an answer text)'
export const MERGED_NOTICE = '(merged with other input; no automatic reply — ask again)'
export const UNREACHABLE = 'mailbox not reachable'
export const SUPERSEDED = 'mailbox: this session is registered by another load'

const ZWSP = '\u200B'
// What Claude Code wraps a plugin's prompt in before the turn starts (seen on 2.1.337):
// "The <plugin> plugin sent a message:\n<text>\n\nThis is how Claude Code surfaces ...".
const ENGINE_TAIL = /^\n\nThis is how Claude Code surfaces a prompt a plugin submits[^\n]*$/

export function frameMessage(sender, text) {
  return (
    `Message from ${sender} via mailbox:\n\n${text}\n\n` +
    `(Your last words of this turn go back to ${sender} as your reply by themselves. ` +
    `To answer in other words, send it to ${sender} once with the mailbox send tool, ` +
    `and nothing more goes back.)`
  )
}

export function frameReply(sender, text) {
  return `Reply from ${sender} via mailbox:\n\n${text}\n\n(This is a reply. Do not answer it.)`
}

/** A plugin prompt starting with `/` is run as a command or refused: lead it with U+200B. */
export function guardSlash(text) {
  return text.startsWith('/') ? ZWSP + text : text
}

/**
 * How a turn's input relates to one prompt we submitted: `exact` (only our text, as the engine
 * wraps a plugin prompt), `merged` (ours plus anything else), or `none`.
 */
export function classifyTurn(turnText, ours, pluginName) {
  if (!turnText.includes(ours)) return 'none'
  let t = turnText.trim()
  const head = `The ${pluginName} plugin sent a message:\n`
  if (t.startsWith(head)) t = t.slice(head.length)
  if (t === ours.trim()) return 'exact'
  if (t.startsWith(ours) && ENGINE_TAIL.test(t.slice(ours.length))) return 'exact'
  return 'merged'
}

const TOOLS = [
  {
    name: 'mailbox_sessions',
    description:
      'List the agent sessions on this machine that the local mailbox knows (Claude Code and Codex): ' +
      'name, harness, activity, folder, title and tags. Use a name from here with the send tool.',
    inputSchema: { type: 'object', properties: {} },
    isReadOnly: true,
  },
  {
    name: 'mailbox_send',
    description:
      'Send a message to another agent session on this machine by its name (see the sessions tool). ' +
      'Its answer comes back to you later as a message; do not wait or poll for it. ' +
      'When a mailbox message asked you something, sending to its sender once during that turn is your reply, ' +
      'and nothing more goes back at the end of the turn.',
    inputSchema: {
      type: 'object',
      properties: {
        to: { type: 'string', description: 'Name of the receiving session' },
        text: { type: 'string', description: 'What to say' },
      },
      required: ['to', 'text'],
    },
  },
  {
    name: 'mailbox_name',
    description:
      'Rename a session in the local mailbox (this one by default): one word, no spaces, at most 64 characters.',
    inputSchema: {
      type: 'object',
      properties: {
        name: { type: 'string', description: 'The new name' },
        ref: { type: 'string', description: 'Another session to rename (name or id); left out, this one' },
      },
      required: ['name'],
    },
  },
  {
    name: 'mailbox_tag',
    description: 'Set key/value tags on a session in the local mailbox (this one by default), at most 8.',
    inputSchema: {
      type: 'object',
      properties: {
        tags: { type: 'object', additionalProperties: { type: 'string' }, description: 'Tags to set' },
        ref: { type: 'string', description: 'Another session (name or id); left out, this one' },
      },
      required: ['tags'],
    },
  },
]

function randomId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`
}

/** Bytes of `s` in UTF-8 (`$.fs.read` offsets count bytes). */
export function utf8Length(s) {
  let n = 0
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i)
    if (c < 0x80) n += 1
    else if (c < 0x800) n += 2
    else if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
      const d = s.charCodeAt(i + 1)
      if (d >= 0xdc00 && d <= 0xdfff) {
        n += 4
        i++
      } else n += 3
    } else n += 3
  }
  return n
}

class Unreachable extends Error {}

function createMailbox($) {
  // ---- per-load state ------------------------------------------------------------
  const loadId = randomId()
  let stateDir = null
  let protocol = PROTOCOL
  let sid = null // the session id registered (or to register)
  let name = null
  let registered = false
  let superseded = false
  let ended = false
  let mailboxBin = null
  let seq = 0
  let heartbeat = null
  let registering = null
  let detachFailedAt = null
  let lastTitle = null
  // ended by /clear or resume: blocked only while the host may still answer it as current, i.e. until another
  // id has registered (or a session.start names it again), so a later /resume of it works
  const endedIds = new Set()
  const titleWatch = { path: null, offset: 0, custom: null, ai: null }
  const tools = new Map() // full tool name -> short name

  const reports = [] // unconfirmed delivery reports, oldest first
  const fates = new Map() // message id -> 'submitting' | 'taken' | 'refused' (dedup within this load)
  const queue = [] // stream items waiting for their turn to be submitted
  let pumping = false
  const pending = [] // submitted, not yet matched to a turn: { id, kind, from, text }
  let turn = null // { turnId, item, replied }
  let lastState = null

  const stream = { child: null, sid: null, restart: null, gen: 0 }

  // ---- plumbing ------------------------------------------------------------------
  const bin = () => mailboxBin || `${$.plugin.root}/bin/mailbox`
  // Only problems are shown: a healthy session keeps Claude Code's line clean.
  let shownProblem = false
  const status = (text) => {
    shownProblem = true
    $.ui.status(text)
  }
  const clearStatus = () => {
    if (!shownProblem) return
    shownProblem = false
    // undefined removes the line; '' leaves an empty "⚠ bos:" behind
    $.ui.status(undefined)
  }

  async function resolveStateDir() {
    if (stateDir) return stateDir
    const r = await $.process.run([
      '/bin/sh',
      '-c',
      'printf %s "${MAILBOX_HOME:-$HOME/.local/state/mailbox}"',
    ])
    stateDir = r.stdout.trim()
    return stateDir
  }

  async function daemonInfo() {
    try {
      const dir = await resolveStateDir()
      const info = JSON.parse(await $.fs.read(`${dir}/daemon.json`))
      const token = (await $.fs.read(`${dir}/token`)).trim()
      if (!info || !info.port || !token) return null
      return { port: info.port, token }
    } catch {
      return null
    }
  }

  let conn = null // { port, token }

  async function request(method, path, body) {
    if (!conn) conn = await daemonInfo()
    if (!conn) throw new Unreachable('no daemon.json')
    let res
    try {
      res = await $.http.fetch(`http://127.0.0.1:${conn.port}${path}`, {
        method,
        headers: { Authorization: `Bearer ${conn.token}`, 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
        timeoutMs: 10000,
      })
    } catch (err) {
      conn = null
      throw new Unreachable(String(err))
    }
    if (res.status === 401 || res.status === 403) {
      conn = null // a new server with another port or token
      throw new Unreachable(`HTTP ${res.status}`)
    }
    let data = {}
    try {
      data = res.text ? JSON.parse(res.text) : {}
    } catch {
      data = { error: res.text }
    }
    return { status: res.status, data }
  }

  const post = (path, body) => request('POST', path, body)

  function lostRegistration() {
    registered = false
  }

  /** The server renames a session from its title: follow the name it answers. */
  function follow(answered) {
    if (typeof answered !== 'string' || !answered) return
    clearStatus()
    name = answered
  }

  // ---- registration ----------------------------------------------------------------
  function ensureRegistered() {
    if (superseded || ended) return Promise.resolve(false)
    if (registered) return Promise.resolve(true)
    if (!registering) {
      registering = doRegister().finally(() => {
        registering = null
      })
    }
    return registering
  }

  let moduleVersion // undefined: not read yet; null: no VERSION file
  /** plugins/bos/mailbox/VERSION of this plugin copy: the server re-execs when it is newer than its own. */
  async function readModuleVersion() {
    if (moduleVersion === undefined) {
      try {
        moduleVersion = (await $.fs.read(`${$.plugin.root}/mailbox/VERSION`)).trim() || null
      } catch {
        moduleVersion = null
      }
    }
    return moduleVersion
  }

  let place // the agterm pane this process runs in; undefined: not read yet
  async function readPlace() {
    if (place === undefined) {
      try {
        const r = await $.process.run(['/bin/sh', '-c', 'printf "%s %s" "$PPID" "$AGTERM_PANE_ID"'])
        const [pid, pane] = r.stdout.trim().split(' ')
        place = { pane_id: pane || null, pid: Number(pid) || null }
      } catch {
        return {} // not known: the server leaves the name alone
      }
    }
    return place
  }

  async function registerOnce() {
    const body = {
      session_id: sid,
      harness: 'claude-code',
      cwd: await $.session.cwd(),
      protocol,
      load_id: loadId,
      ...(await readPlace()),
    }
    const version = await readModuleVersion()
    if (version) body.module_version = version
    if (lastTitle) body.title = lastTitle
    let r = await post('/m/register', body)
    if (r.status === 409 && typeof r.data.max_protocol === 'number' && r.data.max_protocol !== protocol) {
      protocol = r.data.max_protocol
      r = await post('/m/register', { ...body, protocol })
    }
    return r
  }

  async function doRegister() {
    const id = await $.session.id()
    if (endedIds.has(id)) return false // the host has not switched to the new id yet: the next tick does
    if (sid !== id) {
      if (sid !== null) {
        lastTitle = null // the new id's title comes from its own transcript
        Object.assign(titleWatch, { path: null, offset: 0, custom: null, ai: null })
      }
      sid = id
      stopStream()
    }
    let r
    try {
      r = await registerOnce()
    } catch (err) {
      if (!(err instanceof Unreachable)) throw err
      const now = await $.clock.now()
      if (detachFailedAt !== null && now - detachFailedAt < DETACH_BACKOFF_MS) {
        status(UNREACHABLE)
        return false
      }
      try {
        await $.process.run([bin(), 'daemon', '--detach'], { timeoutMs: DETACH_TIMEOUT_MS })
        conn = null
        r = await registerOnce()
        detachFailedAt = null
      } catch (err2) {
        detachFailedAt = now
        status(UNREACHABLE)
        return false
      }
    }
    if (r.status !== 200) {
      status(`${UNREACHABLE}: ${r.data.error || `HTTP ${r.status}`}`)
      return false
    }
    registered = true
    endedIds.clear() // the switch is over: any of them may come back by /resume
    name = null
    follow(r.data.name)
    if (r.data.mailbox_bin) mailboxBin = r.data.mailbox_bin
    await flushReports()
    startStream()
    void checkTitle()
    return true
  }

  async function tick() {
    if (superseded || ended) return
    const id = await $.session.id()
    if (id !== sid) lostRegistration() // after /clear or a resume: register the new id
    if (!registered) {
      await ensureRegistered()
      return
    }
    let r
    try {
      r = await post('/m/heartbeat', { session_id: sid, load_id: loadId, seq: ++seq })
    } catch (err) {
      lostRegistration() // moved or gone: register again at once (starts the server if needed)
      await ensureRegistered()
      return
    }
    if (r.status === 404) {
      lostRegistration()
      await ensureRegistered()
    } else if (r.status === 409) {
      becomeSuperseded()
    } else {
      follow(r.data.name)
      await flushReports()
      await checkTitle()
    }
  }

  function becomeSuperseded() {
    superseded = true
    registered = false
    if (heartbeat) heartbeat.cancel()
    heartbeat = null
    stopStream()
    status(SUPERSEDED)
  }

  function startHeartbeat() {
    if (heartbeat || superseded || ended) return
    heartbeat = $.clock.every(HEARTBEAT_MS, () => {
      void tick().catch(() => {})
    })
  }

  // ---- delivery reports --------------------------------------------------------------
  function report(messageId, fate, reason) {
    const r = { session_id: sid, message_id: messageId, fate }
    if (reason) r.reason = reason
    reports.push(r)
    while (reports.length > MAX_REPORTS) reports.shift()
    void flushReports()
  }

  let flushing = null
  function flushReports() {
    if (!flushing) {
      flushing = (async () => {
        while (registered && reports.length) {
          const r = reports[0]
          let res
          try {
            res = await post('/m/delivery', { load_id: loadId, seq: ++seq, ...r })
          } catch {
            return
          }
          if (res.status === 404 && r.session_id === sid) {
            lostRegistration()
            return
          }
          // a 404 for an earlier session id (before /clear): the server has dropped that session
          // 200, or a 4xx the server will never accept: either way it is settled
          if (reports[0] === r) reports.shift()
        }
      })().finally(() => {
        flushing = null
      })
    }
    return flushing
  }

  // ---- receiving --------------------------------------------------------------------
  function stopStream() {
    stream.gen++
    if (stream.restart) {
      stream.restart.cancel()
      stream.restart = null
    }
    const child = stream.child
    stream.child = null
    if (child && typeof child.return === 'function') {
      try {
        void Promise.resolve(child.return()).catch(() => {})
      } catch {
        // already ended
      }
    }
  }

  function startStream() {
    if (stream.child || superseded || ended || !registered) return
    const gen = ++stream.gen
    const forSid = sid
    const child = $.process.spawn({ argv: [bin(), 'stream', forSid, '--load', loadId] })
    stream.child = child
    stream.sid = forSid
    void (async () => {
      let buf = ''
      try {
        for await (const piece of child) {
          if (gen !== stream.gen) break
          if (piece.stream !== 'stdout') continue
          buf += piece.text
          let nl
          while ((nl = buf.indexOf('\n')) >= 0) {
            const line = buf.slice(0, nl).trim()
            buf = buf.slice(nl + 1)
            if (line) onStreamLine(line)
          }
        }
      } catch {
        // the child could not start or died: restart below
      }
      if (gen !== stream.gen) return
      stream.child = null
      if (superseded || ended) return
      stream.restart = $.clock.after(STREAM_RESTART_MS, () => {
        stream.restart = null
        if (gen === stream.gen) startStream()
      })
    })()
  }

  function onStreamLine(line) {
    let item
    try {
      item = JSON.parse(line)
    } catch {
      return
    }
    if (!item || item.type !== 'message' || typeof item.id !== 'string') return
    const fate = fates.get(item.id)
    if (fate === 'taken' || fate === 'refused') {
      // handed again (server restart): never into the model twice; confirm its fate again
      report(item.id, fate)
      return
    }
    if (fate === 'submitting' || queue.some((q) => q.id === item.id)) return
    queue.push(item)
    void pump()
  }

  async function pump() {
    if (pumping) return
    pumping = true
    try {
      while (queue.length && !superseded && !ended) {
        const item = queue.shift()
        const from = (item.from && item.from.name) || 'unknown'
        const framed = item.kind === 'reply' ? frameReply(from, item.text) : frameMessage(from, item.text)
        const text = guardSlash(framed)
        const entry = { id: item.id, kind: item.kind, from, text }
        fates.set(item.id, 'submitting')
        pending.push(entry)
        let fate = 'taken'
        let reason
        try {
          const r = await $.prompt.submit({ text })
          if (r && typeof r.drop === 'string') {
            fate = 'refused'
            reason = r.drop || 'prompt refused by Claude Code'
          }
        } catch (err) {
          fate = 'refused'
          reason = `prompt refused by Claude Code: ${err && err.message ? err.message : err}`
        }
        if (fate === 'refused') {
          const i = pending.indexOf(entry)
          if (i >= 0) pending.splice(i, 1)
        }
        fates.set(item.id, fate)
        report(item.id, fate, reason)
      }
    } finally {
      pumping = false
    }
  }

  // ---- turns and the reply rule ---------------------------------------------------------
  async function event(type, extra) {
    if (!registered) return
    try {
      const r = await post('/m/event', { session_id: sid, load_id: loadId, seq: ++seq, type, ...extra })
      if (r.status === 404) lostRegistration()
      else if (r.status === 200) follow(r.data.name)
    } catch {
      // liveness only
    }
  }

  async function sendTo(to, text, kind) {
    return post('/m/send', { session_id: sid, to, text, kind })
  }

  async function onTurnStart(e) {
    if (!registered && !superseded && !ended) void ensureRegistered()
    let item = null
    for (const p of [...pending]) {
      const how = classifyTurn(e.text || '', p.text, $.plugin.name)
      if (how === 'none') continue
      pending.splice(pending.indexOf(p), 1)
      if (how === 'exact' && !item) {
        item = p
      } else if (p.kind === 'message') {
        // ours merged with other input: no automatic reply, tell the sender so
        void sendTo(p.from, MERGED_NOTICE, 'reply').catch(() => {})
      }
    }
    turn = { turnId: e.turnId, item, replied: false }
    void event('turn-start', { turn_id: e.turnId }) // liveness only: never hold the turn's start
  }

  async function onTurnComplete(e) {
    const t = turn && turn.turnId === e.turnId ? turn : null
    if (t) turn = null
    await event('turn-end', { turn_id: e.turnId })
    if (!t || !t.item || t.item.kind !== 'message' || t.replied) return
    const answer = typeof e.answer === 'string' && e.answer.trim() ? e.answer : EMPTY_ANSWER
    try {
      await sendTo(t.item.from, answer, 'reply')
    } catch {
      // server gone: the sender's message stays unanswered
    }
  }

  // ---- title -----------------------------------------------------------------------
  async function checkTitle() {
    try {
      const info = await $.session.info()
      const path = info && info.transcriptPath
      if (!path) return
      if (titleWatch.path !== path) {
        Object.assign(titleWatch, { path, offset: 0, custom: null, ai: null })
      }
      const { size } = await $.fs.stat(path)
      if (size < titleWatch.offset) Object.assign(titleWatch, { offset: 0, custom: null, ai: null })
      while (size > titleWatch.offset) {
        const length = Math.min(size - titleWatch.offset, TITLE_READ_MAX)
        const chunk = await $.fs.read(path, { offset: titleWatch.offset, length })
        const last = chunk.lastIndexOf('\n')
        if (last < 0) {
          if (length < TITLE_READ_MAX) break // a line still being written
          titleWatch.offset += length
          continue
        }
        scanTitles(chunk.slice(0, last))
        titleWatch.offset += utf8Length(chunk.slice(0, last + 1))
      }
      const title = titleWatch.custom || titleWatch.ai
      if (title && title !== lastTitle) {
        lastTitle = title
        await event('title', { title })
      }
    } catch {
      // no transcript yet
    }
  }

  function scanTitles(text) {
    for (const line of text.split('\n')) {
      if (!line.includes('-title"')) continue
      let row
      try {
        row = JSON.parse(line)
      } catch {
        continue
      }
      if (row.type === 'custom-title' && typeof row.customTitle === 'string') titleWatch.custom = row.customTitle
      else if (row.type === 'ai-title' && typeof row.aiTitle === 'string') titleWatch.ai = row.aiTitle
    }
  }

  // ---- tools --------------------------------------------------------------------------
  async function registerTools() {
    for (const spec of TOOLS) {
      try {
        const r = await $.tool.register({ ...spec, isDeferred: false })
        tools.set(r.tool, spec.name)
      } catch {
        // an older host: no tools, delivery still works
      }
    }
  }

  function failure(r) {
    return { deny: `mailbox: ${(r.data && r.data.error) || `HTTP ${r.status}`}` }
  }

  async function serveTool(short, e) {
    if (!(await ensureRegistered())) return { deny: `${UNREACHABLE}; try again in a moment` }
    if (short === 'mailbox_sessions') {
      const r = await request('GET', `/m/sessions?session_id=${encodeURIComponent(sid)}`)
      if (r.status !== 200) return failure(r)
      const rows = (r.data.sessions || []).map((s) => {
        const bits = [s.name, s.harness, s.live === false ? 'offline' : s.activity]
        if (s.id === sid) bits.push('(this session)')
        if (s.cwd) bits.push(s.cwd)
        if (s.given) bits.push(`also: ${s.given}`)
        if (s.title) bits.push(`title: ${s.title}`)
        const tags = Object.entries(s.tags || {}).map(([k, v]) => `${k}=${v}`)
        if (tags.length) bits.push(`tags: ${tags.join(',')}`)
        return bits.join('  ')
      })
      return { result: rows.length ? rows.join('\n') : 'no sessions' }
    }
    if (short === 'mailbox_send') {
      const to = String(e.to || '')
      const t = turn
      const asReply = !!(t && t.item && t.item.kind === 'message' && !t.replied && to === t.item.from)
      const r = await sendTo(to, String(e.text || ''), asReply ? 'reply' : 'message')
      if (r.status !== 200) return failure(r)
      if (asReply) t.replied = true
      const head = asReply ? `replied to ${to}` : `sent to ${to}`
      return { result: [`${head} (${r.data.message_id})`, r.data.note].filter(Boolean).join('\n') }
    }
    if (short === 'mailbox_name') {
      const body = { session_id: sid, name: String(e.name || '') }
      if (e.ref) body.ref = String(e.ref)
      const r = await post('/m/name', body)
      if (r.status !== 200) return failure(r)
      if (!e.ref || e.ref === sid || e.ref === name) follow(r.data.name)
      if (r.data.also) {
        return { result: `shown as ${r.data.name} (its agterm tab names it); ${r.data.also} reaches it too` }
      }
      return { result: `named ${r.data.name}` }
    }
    if (short === 'mailbox_tag') {
      const body = { session_id: sid, tags: e.tags || {} }
      if (e.ref) body.ref = String(e.ref)
      const r = await post('/m/tag', body)
      if (r.status !== 200) return failure(r)
      const tags = Object.entries(r.data.tags || {}).map(([k, v]) => `${k}=${v}`)
      return { result: `${r.data.name}: ${tags.join(',') || '-'}` }
    }
    return { deny: `mailbox: unknown tool ${short}` }
  }

  // ---- what the hooks call ------------------------------------------------------------
  async function start() {
    endedIds.delete(await $.session.id())
    await registerTools()
    try {
      await ensureRegistered()
    } catch {
      status(UNREACHABLE) // the heartbeat tries again
    }
    startHeartbeat()
  }

  async function end(reason) {
    const old = sid
    stopStream()
    if (old && !superseded) {
      try {
        await post('/m/end', { session_id: old, load_id: loadId })
      } catch {
        // the server prunes it as offline
      }
    }
    if (reason === 'clear' || reason === 'resume') {
      if (old) endedIds.add(old)
      lostRegistration() // the next heartbeat or prompt registers the new id
      lastTitle = null // the new id's title comes from its own transcript
      pending.length = 0
      queue.length = 0
      turn = null
    } else {
      ended = true
      registered = false
      if (heartbeat) heartbeat.cancel()
      heartbeat = null
    }
  }

  function sessionState(e) {
    if (e.status === 'waiting' && lastState !== 'waiting') void event('dialog-open')
    else if (e.status === 'busy' && lastState === 'waiting') void event('dialog-closed')
    lastState = e.status
  }

  async function toolCall(e) {
    const short = tools.get(e.tool)
    if (!short) return null
    try {
      return await serveTool(short, e)
    } catch (err) {
      return { deny: `mailbox: ${err && err.message ? err.message : err}` }
    }
  }

  return {
    start,
    end,
    sessionState,
    toolCall,
    turnStart: onTurnStart,
    turnComplete: onTurnComplete,
    checkTitle,
  }
}

const main = (e) => e.agentId === undefined

export function register(on) {
  // One mailbox per load, made with the `$` of this load's session.start and kept for its
  // timers, the stream loop and the other hooks.
  let mb = null

  on('session.start', async ($, e, next) => {
    const r = await next(e)
    if (!mb) mb = createMailbox($)
    await mb.start()
    return r
  })

  on('session.end', async ($, e, next) => {
    if (mb) await mb.end(e.reason)
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (mb && main(e)) await mb.turnStart(e)
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const r = await next(e)
    if (mb && main(e)) await mb.turnComplete(e)
    return r
  })

  on('session.state', async ($, e, next) => {
    if (mb) mb.sessionState(e)
    return next(e)
  })

  on('command.run', async ($, e, next) => {
    const r = await next(e)
    if (mb && e.command === 'rename') void mb.checkTitle()
    return r
  }).catch(($, e, next) => next(e))

  on('tool.call', async ($, e, next) => {
    const answer = mb ? await mb.toolCall(e) : null
    return answer || next(e)
  }).catch(($, e, next) => (next.called ? next(e) : { deny: 'mailbox: the tool failed' }))
}
