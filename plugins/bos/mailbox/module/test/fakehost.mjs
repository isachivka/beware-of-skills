import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** plugins/bos/mailbox/VERSION, as the real plugin root holds it. */
export const VERSION_FILE = join(dirname(fileURLToPath(import.meta.url)), '../../VERSION')

// A fake Claude Code `$` host for the mailbox module: hooks, a controllable clock, a fake
// mailbox server behind `$.http.fetch`, fake `mailbox stream` children behind `$.process.spawn`,
// and `$.prompt.submit` calls the test resolves by hand.

export const settle = async (rounds = 30) => {
  for (let i = 0; i < rounds; i++) await new Promise((r) => setImmediate(r))
}

function deferred() {
  let resolve, reject
  const promise = new Promise((a, b) => {
    resolve = a
    reject = b
  })
  return { promise, resolve, reject }
}

/** A `mailbox stream` child: push NDJSON items, end it, see whether it was killed. */
class FakeChild {
  constructor(argv) {
    this.argv = argv
    this.pieces = []
    this.waiting = null
    this.done = false
    this.killed = false
    this.result = Promise.resolve({ code: 0, signal: null })
  }
  push(item) {
    this.write(JSON.stringify(item) + '\n')
  }
  write(text, stream = 'stdout') {
    this.pieces.push({ stream, text })
    this.wake()
  }
  end() {
    this.done = true
    this.wake()
  }
  wake() {
    if (this.waiting) {
      const w = this.waiting
      this.waiting = null
      w()
    }
  }
  return() {
    this.killed = true
    this.end()
    return Promise.resolve({ done: true, value: undefined })
  }
  [Symbol.asyncIterator]() {
    return {
      next: async () => {
        for (;;) {
          if (this.pieces.length) return { done: false, value: this.pieces.shift() }
          if (this.done) return { done: true, value: undefined }
          await new Promise((r) => (this.waiting = r))
        }
      },
      return: () => this.return(),
    }
  }
}

/** The mailbox server as the module sees it over TCP. */
export class FakeServer {
  constructor(host) {
    this.host = host
    this.up = true
    this.port = 4100
    this.token = 'tok'
    this.maxProtocol = 1
    this.requests = []
    this.sessions = new Map() // id -> load
    this.routes = {} // path -> (body, req) => { status, body } | undefined
    this.nextName = 'alpha'
    this.msgSeq = 0
  }
  writeState() {
    const dir = this.host.stateDir
    this.host.files.set(`${dir}/daemon.json`, JSON.stringify({ port: this.port, pid: 1, version: '0.1.0', protocol: 1 }))
    this.host.files.set(`${dir}/token`, this.token + '\n')
  }
  start() {
    this.up = true
    this.writeState()
  }
  stop() {
    this.up = false
  }
  restart() {
    // a fresh server process: forgets every registration
    this.sessions.clear()
    this.start()
  }
  of(path) {
    return this.requests.filter((r) => r.path === path)
  }
  handle(method, path, headers, body) {
    const req = { method, path: path.split('?')[0], query: path.split('?')[1] || '', headers, body }
    this.requests.push(req)
    const custom = this.routes[req.path] && this.routes[req.path](body, req)
    if (custom) return custom
    if (headers.Authorization !== `Bearer ${this.token}`) return { status: 401, body: { error: 'bad token' } }
    switch (req.path) {
      case '/m/register':
        if (body.protocol > this.maxProtocol)
          return { status: 409, body: { error: 'protocol too new', max_protocol: this.maxProtocol } }
        this.sessions.set(body.session_id, body.load_id)
        return {
          status: 200,
          body: { name: this.nextName, mailbox_bin: '/srv/bin/mailbox', protocol: body.protocol, server_version: '0.1.0' },
        }
      case '/m/heartbeat':
        if (!this.sessions.has(body.session_id)) return { status: 404, body: { error: 'unknown session id' } }
        if (this.sessions.get(body.session_id) !== body.load_id)
          return { status: 409, body: { error: 'registered by another load' } }
        return { status: 200, body: { name: this.nextName } }
      case '/m/send':
        return { status: 200, body: { message_id: `m${++this.msgSeq}` } }
      case '/m/name':
        return { status: 200, body: { name: body.name } }
      case '/m/tag':
        return { status: 200, body: { name: this.nextName, tags: body.tags } }
      case '/m/sessions':
        return {
          status: 200,
          body: {
            sessions: [
              { id: 'S1', name: 'alpha', harness: 'claude-code', activity: 'idle', live: true, cwd: '/w/alpha', tags: {} },
              { id: 'S2', name: 'beta', harness: 'codex', activity: 'running', live: true, cwd: '/w/beta', tags: { team: 'x' } },
            ],
          },
        }
      case '/m/event':
        if (!this.sessions.has(body.session_id)) return { status: 404, body: { error: 'unknown session id' } }
        if (body.type === 'title' && this.renameOnTitle) this.nextName = this.renameOnTitle(body.title)
        return { status: 200, body: { name: this.nextName } }
      case '/m/end':
        this.sessions.delete(body.session_id)
        return { status: 200, body: {} }
      default:
        if (body && body.session_id && !this.sessions.has(body.session_id))
          return { status: 404, body: { error: 'unknown session id' } }
        return { status: 200, body: {} }
    }
  }
}

export class FakeHost {
  constructor({ pluginName = 'bos', root = '/plug', sessionId = 'S1', cwd = '/w/alpha' } = {}) {
    this.pluginName = pluginName
    this.root = root
    this.sessionId = sessionId
    this.cwd = cwd
    this.stateDir = '/home/me/.local/state/mailbox'
    this.place = '4242 '
    this.transcript = '/home/me/.claude/projects/w/S1.jsonl'
    this.files = new Map()
    this.files.set(`${root}/mailbox/VERSION`, readFileSync(VERSION_FILE, 'utf8'))
    this.hooks = []
    this.now = 0
    this.timers = []
    this.timerSeq = 0
    this.runs = []
    this.children = []
    this.submits = [] // { text, deferred }
    this.autoSubmit = null // (text) => result, to resolve at once
    this.registeredTools = []
    this.statusLine = undefined
    this.server = new FakeServer(this)
    this.server.start()
    this.onDetach = () => this.server.start()
    this.$ = this.makeDollar()
  }

  // ---- `on` for register(on) ------------------------------------------------------
  on = (event, a, b) => {
    const fn = typeof a === 'function' ? a : b
    const matcher = typeof a === 'function' ? undefined : a
    const entry = { event, matcher, fn, onError: null }
    this.hooks.push(entry)
    return {
      catch(handler) {
        entry.onError = handler
        return this
      },
    }
  }

  /** Raise an event through the module's hooks; `core` is what the engine beneath answers. */
  async emit(event, e, core = (x) => x) {
    const chain = this.hooks.filter((h) => h.event === event && this.matches(h.matcher, e))
    const run = async (i, input) => {
      if (i >= chain.length) return core(input)
      const h = chain[i]
      let called = false
      const next = (x) => {
        called = true
        return run(i + 1, x)
      }
      try {
        return await h.fn(this.$, input, next)
      } catch (err) {
        if (!h.onError) throw err
        next.called = called
        return h.onError(this.$, input, next)
      }
    }
    return run(0, Object.freeze({ ...e }))
  }

  matches(m, e) {
    if (!m) return true
    return Object.entries(m).every(([k, v]) => e[k] === v)
  }

  // ---- clock ----------------------------------------------------------------------
  async advance(ms) {
    const until = this.now + ms
    for (;;) {
      await settle()
      const due = this.timers.filter((t) => t.at <= until).sort((x, y) => x.at - y.at)[0]
      if (!due) break
      this.now = due.at
      if (due.every) due.at += due.every
      else this.timers = this.timers.filter((t) => t !== due)
      due.fn()
    }
    this.now = until
    await settle()
  }

  // ---- turns ----------------------------------------------------------------------
  /** The text Claude Code gives turn.start for a plugin prompt (as seen on 2.1.337). */
  wrapped(text) {
    return (
      `The ${this.pluginName} plugin sent a message:\n${text}\n\n` +
      'This is how Claude Code surfaces a prompt a plugin submits between turns — it starts this turn in ' +
      "the user's place. Address the message above."
    )
  }

  async turn(turnId, text, answer, { beforeEnd } = {}) {
    await this.emit('turn.start', { text, turnId })
    await settle()
    if (beforeEnd) await beforeEnd()
    await this.emit('turn.complete', { answer, turnId, reason: 'answer', durationMs: 1, isAborted: false }, () => ({
      text: answer,
    }))
    await settle()
  }

  tool(short, args) {
    return this.emit('tool.call', { tool: `mcp__${this.pluginName}__mailbox_${short}`, tool_use_id: 'tu1', ...args }, () => ({
      deny: 'no hook answered',
    }))
  }

  // ---- `$` --------------------------------------------------------------------------
  makeDollar() {
    const host = this
    const enoent = (p) => Object.assign(new Error(`ENOENT ${p}`), { code: 'ENOENT' })
    return {
      plugin: { name: host.pluginName, root: host.root },
      session: {
        id: async () => host.sessionId,
        cwd: async () => host.cwd,
        info: async () => ({ transcriptPath: host.transcript, platform: 'macos' }),
      },
      fs: {
        read: async (p, opts) => {
          if (!host.files.has(p)) throw enoent(p)
          const buf = Buffer.from(host.files.get(p), 'utf8')
          if (!opts) return buf.toString('utf8')
          const off = opts.offset || 0
          const len = opts.length === undefined ? buf.length - off : opts.length
          return buf.subarray(off, off + len).toString('utf8')
        },
        stat: async (p) => {
          if (!host.files.has(p)) throw enoent(p)
          return { kind: 'file', size: Buffer.byteLength(host.files.get(p), 'utf8'), mtimeMs: 0, isLink: false }
        },
      },
      process: {
        run: async (argv, init) => {
          host.runs.push({ argv, init })
          if (argv[0] === '/bin/sh' && argv[2].includes('AGTERM_PANE_ID')) {
            return { exitCode: 0, stdout: host.place, stderr: '' }
          }
          if (argv[0] === '/bin/sh') return { exitCode: 0, stdout: host.stateDir, stderr: '' }
          if (argv[1] === 'daemon' && argv[2] === '--detach') {
            host.onDetach()
            return { exitCode: 0, stdout: 'mailbox server running (pid 1)\n', stderr: '' }
          }
          return { exitCode: 1, stdout: '', stderr: 'unknown' }
        },
        spawn: (req) => {
          const c = new FakeChild(req.argv)
          host.children.push(c)
          return c
        },
      },
      http: {
        fetch: async (url, init = {}) => {
          const u = new URL(url)
          const info = host.files.get(`${host.stateDir}/daemon.json`)
          const port = info ? JSON.parse(info).port : null
          if (!host.server.up || u.hostname !== '127.0.0.1' || Number(u.port) !== port) {
            throw new Error(`ECONNREFUSED ${url}`)
          }
          const body = init.body === undefined ? undefined : JSON.parse(init.body)
          const r = host.server.handle(init.method || 'GET', u.pathname + u.search, init.headers || {}, body)
          return { status: r.status, ok: r.status < 300, headers: {}, text: JSON.stringify(r.body) }
        },
      },
      prompt: {
        submit: (args) => {
          const d = deferred()
          host.submits.push({ text: args.text, args, ...d })
          if (host.autoSubmit) d.resolve(host.autoSubmit(args.text))
          return d.promise
        },
      },
      tool: {
        register: async (spec) => {
          host.registeredTools.push(spec)
          return { tool: `mcp__${host.pluginName}__${spec.name}`, dispose: async () => {} }
        },
      },
      ui: {
        status: (text) => {
          host.statusLine = text
        },
      },
      clock: {
        now: async () => host.now,
        sleep: (ms) => new Promise((r) => host.timers.push({ id: ++host.timerSeq, at: host.now + ms, fn: r })),
        after: (ms, fn) => {
          const t = { id: ++host.timerSeq, at: host.now + ms, fn }
          host.timers.push(t)
          return { cancel: () => (host.timers = host.timers.filter((x) => x !== t)) }
        },
        every: (ms, fn) => {
          const t = { id: ++host.timerSeq, at: host.now + ms, every: ms, fn }
          host.timers.push(t)
          return { cancel: () => (host.timers = host.timers.filter((x) => x !== t)) }
        },
      },
    }
  }
}
