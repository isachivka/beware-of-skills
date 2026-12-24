import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  register,
  frameMessage,
  frameReply,
  guardSlash,
  classifyTurn,
  utf8Length,
  EMPTY_ANSWER,
  MERGED_NOTICE,
  MAX_REPORTS,
} from '../register.js'
import { FakeHost, VERSION_FILE, settle } from './fakehost.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const framesPy = readFileSync(join(here, '../../localmail/frames.py'), 'utf8')
const fixture = (name) => JSON.parse(readFileSync(join(here, '../../fixtures', name), 'utf8'))

async function started(opts) {
  const host = new FakeHost(opts)
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd, surface: 'terminal', isInteractive: true }, (e) => ({ cwd: e.cwd }))
  await settle()
  return host
}

const msg = (id, text = 'review the parser', from = 'beta', kind = 'message') => ({
  type: 'message',
  id,
  kind,
  from: { name: from, harness: 'codex' },
  text,
})

const lastSend = (host) => host.server.of('/m/send').at(-1)

// ---- wording mirrors frames.py --------------------------------------------------------

test('notices and frames match frames.py word for word', () => {
  const py = (name) => framesPy.match(new RegExp(`^${name} = "(.*)"$`, 'm'))[1]
  assert.equal(EMPTY_ANSWER, py('EMPTY_ANSWER'))
  assert.equal(MERGED_NOTICE, py('MERGED_NOTICE'))
  const flat = framesPy.replace(/"\s*\n\s*"/g, '')
  const tpl = (name) => JSON.parse('"' + flat.match(new RegExp(`${name} = \\(?\\s*"(.*?)"\\s*\\)?\\n`))[1] + '"')
  assert.equal(frameMessage('bob', 'hi'), tpl('_MESSAGE').replaceAll('{sender}', 'bob').replace('{text}', 'hi'))
  assert.equal(frameReply('bob', 'hi'), tpl('_REPLY').replaceAll('{sender}', 'bob').replace('{text}', 'hi'))
})

test('text starting with / gets U+200B prepended, other text is left alone', () => {
  assert.equal(guardSlash('/compact now'), '​/compact now')
  assert.equal(guardSlash('Message from x'), 'Message from x')
})

test('classifyTurn: engine-wrapped own prompt is exact; extra text is merged; absent is none', () => {
  const host = new FakeHost()
  const ours = frameMessage('beta', 'hi')
  assert.equal(classifyTurn(ours, ours, 'bos'), 'exact')
  assert.equal(classifyTurn(host.wrapped(ours), ours, 'bos'), 'exact')
  assert.equal(classifyTurn(host.wrapped(ours) + '\nalso fix the tests', ours, 'bos'), 'merged')
  assert.equal(classifyTurn('fix the tests\n' + ours, ours, 'bos'), 'merged')
  assert.equal(classifyTurn('fix the tests', ours, 'bos'), 'none')
})

test('utf8Length counts bytes', () => {
  assert.equal(utf8Length('ab'), 2)
  assert.equal(utf8Length('я'), 2)
  assert.equal(utf8Length('—'), 3)
  assert.equal(utf8Length('😀'), 4)
})

// ---- registration -----------------------------------------------------------------------

test('session.start registers with the guarded request and shows the name', async () => {
  const host = await started()
  const [reg] = host.server.of('/m/register')
  assert.ok(reg, 'registered')
  assert.equal(reg.method, 'POST')
  assert.equal(reg.headers.Authorization, 'Bearer tok')
  assert.equal(reg.headers.Origin, undefined)
  const want = fixture('m-register.json').examples[0].request
  assert.deepEqual(Object.keys(reg.body).sort(), Object.keys(want).filter((k) => k !== 'title').sort())
  assert.equal(reg.body.session_id, 'S1')
  assert.equal(reg.body.harness, 'claude-code')
  assert.equal(reg.body.cwd, '/w/alpha')
  assert.equal(reg.body.protocol, 1)
  assert.equal(typeof reg.body.load_id, 'string')
  assert.ok(!host.statusLine)
  const names = host.registeredTools.map((t) => t.name).sort()
  assert.deepEqual(names, ['mailbox_name', 'mailbox_send', 'mailbox_sessions', 'mailbox_tag'])
  assert.ok(host.registeredTools.every((t) => t.isDeferred === false))
})

test('register sends the agterm pane and the pid; null pane outside agterm', async () => {
  const outside = await started()
  assert.equal(outside.server.of('/m/register')[0].body.pane_id, null)
  assert.equal(outside.server.of('/m/register')[0].body.pid, 4242)
  const host = new FakeHost()
  host.place = '4242 P-1'
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd, surface: 'terminal', isInteractive: true }, (e) => ({ cwd: e.cwd }))
  await settle()
  assert.equal(host.server.of('/m/register')[0].body.pane_id, 'P-1')
})

test('register sends module_version read from the plugin VERSION file', async () => {
  const host = await started()
  const [reg] = host.server.of('/m/register')
  assert.equal(reg.body.module_version, readFileSync(VERSION_FILE, 'utf8').trim())
  assert.match(reg.body.module_version, /^\d+\.\d+\.\d+$/)
})

test('without a VERSION file register still goes through, with no module_version', async () => {
  const host = new FakeHost()
  host.files.delete(`${host.root}/mailbox/VERSION`)
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd, surface: 'terminal', isInteractive: true }, (e) => ({ cwd: e.cwd }))
  await settle()
  const [reg] = host.server.of('/m/register')
  assert.ok(reg, 'registered')
  assert.equal('module_version' in reg.body, false)
})

test('server unreachable: spawns `mailbox daemon --detach`, then registers', async () => {
  const host = new FakeHost()
  host.server.stop()
  host.files.delete(`${host.stateDir}/daemon.json`)
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd }, (e) => ({ cwd: e.cwd }))
  await settle()
  const detach = host.runs.find((r) => r.argv[1] === 'daemon')
  assert.deepEqual(detach.argv, ['/plug/bin/mailbox', 'daemon', '--detach'])
  assert.equal(host.server.of('/m/register').length, 1)
  assert.ok(!host.statusLine)
})

test('server stays unreachable: status says so', async () => {
  const host = new FakeHost()
  host.server.stop()
  host.onDetach = () => {}
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd }, (e) => ({ cwd: e.cwd }))
  await settle()
  assert.equal(host.statusLine, 'mailbox not reachable')
})

test('409 on register: retries with max_protocol', async () => {
  const host = new FakeHost()
  let first = true
  host.server.routes['/m/register'] = (body) => {
    if (first) {
      first = false
      return { status: 409, body: { error: 'protocol 1 is newer than this server supports (0)', max_protocol: 0 } }
    }
  }
  host.server.maxProtocol = 0
  register(host.on)
  await host.emit('session.start', { cwd: host.cwd }, (e) => ({ cwd: e.cwd }))
  await settle()
  const regs = host.server.of('/m/register')
  assert.equal(regs.length, 2)
  assert.equal(regs[0].body.protocol, 1)
  assert.equal(regs[1].body.protocol, 0)
  assert.ok(!host.statusLine)
})

test('heartbeat every 5 s; 404 means register again', async () => {
  const host = await started()
  await host.advance(5000)
  assert.equal(host.server.of('/m/heartbeat').length, 1)
  host.server.restart() // forgets the session
  await host.advance(5000)
  assert.equal(host.server.of('/m/register').length, 2)
  const hb = host.server.of('/m/heartbeat')
  assert.ok(hb[1].body.seq > hb[0].body.seq, 'sequence increases')
})

test('heartbeat 409 (another load): stop heartbeat and stream, do nothing more', async () => {
  const host = await started()
  host.server.sessions.set('S1', 'some-other-load')
  await host.advance(5000)
  assert.equal(host.children[0].killed, true)
  assert.match(host.statusLine, /another load/)
  const before = host.server.requests.length
  await host.advance(30000)
  assert.equal(host.server.requests.length, before)
  assert.equal(host.children.length, 1)
})

// ---- stream -----------------------------------------------------------------------------

test('stream: spawns `mailbox stream <id> --load <load>` and restarts 3 s after it exits', async () => {
  const host = await started()
  const load = host.server.of('/m/register')[0].body.load_id
  assert.equal(host.children.length, 1)
  assert.deepEqual(host.children[0].argv, ['/srv/bin/mailbox', 'stream', 'S1', '--load', load])
  host.children[0].end()
  await host.advance(2900)
  assert.equal(host.children.length, 1)
  await host.advance(100)
  assert.equal(host.children.length, 2)
})

test('stream lines split across pieces are joined', async () => {
  const host = await started()
  host.autoSubmit = (text) => ({ text })
  const line = JSON.stringify(msg('a1')) + '\n'
  host.children[0].write(JSON.stringify({ type: 'ping' }) + '\n' + line.slice(0, 10))
  await settle()
  assert.equal(host.submits.length, 0)
  host.children[0].write(line.slice(10))
  await settle()
  assert.equal(host.submits.length, 1)
  assert.equal(host.submits[0].text, frameMessage('beta', 'review the parser'))
  assert.equal(host.submits[0].args.asUser, undefined)
})

// ---- delivery -----------------------------------------------------------------------------

test('RF2: second prompt.submit only after the first resolves', async () => {
  const host = await started()
  host.children[0].push(msg('a1', 'one'))
  host.children[0].push(msg('a2', 'two'))
  await settle()
  assert.equal(host.submits.length, 1)
  host.submits[0].resolve({ text: host.submits[0].text })
  await settle()
  assert.equal(host.submits.length, 2)
  assert.equal(host.submits[1].text, frameMessage('beta', 'two'))
  const fates = host.server.of('/m/delivery').map((r) => [r.body.message_id, r.body.fate])
  assert.deepEqual(fates, [['a1', 'taken']])
})

test('refusal is reported and lets the next one go', async () => {
  const host = await started()
  host.children[0].push(msg('a1', 'one'))
  host.children[0].push(msg('a2', 'two'))
  await settle()
  host.submits[0].resolve({ drop: 'a Stop stands' })
  await settle()
  assert.equal(host.submits.length, 2)
  const [d] = host.server.of('/m/delivery')
  assert.equal(d.body.fate, 'refused')
  assert.equal(d.body.reason, 'a Stop stands')
  assert.equal(d.body.load_id, host.server.of('/m/register')[0].body.load_id)
})

test('RF1: the same message id handed twice is submitted once, and its fate confirmed again', async () => {
  const host = await started()
  host.autoSubmit = (text) => ({ text })
  host.children[0].push(msg('a1'))
  await settle()
  // server restarts; re-registered; the new stream hands the same id again
  host.server.restart()
  await host.advance(5000)
  host.children[0].end()
  await host.advance(3000)
  const child = host.children.at(-1)
  child.push(msg('a1'))
  await settle()
  assert.equal(host.submits.length, 1)
  const fates = host.server.of('/m/delivery').map((r) => [r.body.message_id, r.body.fate])
  assert.deepEqual(fates.at(-1), ['a1', 'taken'])
})

test('same id while still being submitted is ignored', async () => {
  const host = await started()
  host.children[0].push(msg('a1'))
  host.children[0].push(msg('a1'))
  await settle()
  host.submits[0].resolve({ text: 'x' })
  await settle()
  assert.equal(host.submits.length, 1)
})

test('unconfirmed delivery reports are kept (at most 64) and resent after re-register', async () => {
  const host = await started()
  host.autoSubmit = (text) => ({ text })
  host.server.routes['/m/delivery'] = () => ({ status: 404, body: { error: 'unknown session id' } })
  for (let i = 0; i < MAX_REPORTS + 6; i++) host.children[0].push(msg(`m${i}`))
  await settle(200)
  delete host.server.routes['/m/delivery']
  const before = host.server.of('/m/delivery').length
  await host.advance(5000) // registers again, then resends
  await settle(200)
  const resent = host.server.of('/m/delivery').slice(before)
  assert.equal(resent.length, MAX_REPORTS)
  assert.equal(resent[0].body.message_id, 'm6')
  assert.equal(resent.at(-1).body.message_id, `m${MAX_REPORTS + 5}`)
  const seqs = resent.map((r) => r.body.seq)
  assert.deepEqual(seqs, [...seqs].sort((a, b) => a - b))
})

// ---- reply rule -----------------------------------------------------------------------------

async function delivered(host, item) {
  host.autoSubmit = (text) => ({ text })
  host.children.at(-1).push(item)
  await settle()
  return host.submits.at(-1).text
}

test('turn whose text is our frame: the answer goes back as the reply at turn.complete', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1', 'what is 2+2?'))
  await host.turn('t1', host.wrapped(text), '4')
  const s = lastSend(host)
  assert.deepEqual(s.body, { session_id: 'S1', to: 'beta', text: '4', kind: 'reply' })
  const ev = host.server.of('/m/event').map((r) => r.body.type)
  assert.deepEqual(ev, ['turn-start', 'turn-end'])
})

test('empty answer: EMPTY_ANSWER goes back', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1'))
  await host.turn('t1', host.wrapped(text), '  ')
  assert.equal(lastSend(host).body.text, EMPTY_ANSWER)
})

test('RF3: frame plus other text: no reply at turn end, sender gets MERGED_NOTICE', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1'))
  await host.turn('t1', 'please also run the tests\n' + host.wrapped(text), 'done')
  const sends = host.server.of('/m/send')
  assert.equal(sends.length, 1)
  assert.deepEqual(sends[0].body, { session_id: 'S1', to: 'beta', text: MERGED_NOTICE, kind: 'reply' })
})

test('send tool to the same sender during the turn is the reply; nothing at turn end', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1'))
  let out
  await host.turn('t1', host.wrapped(text), 'final words', {
    beforeEnd: async () => {
      out = await host.tool('send', { to: 'beta', text: 'here you go' })
    },
  })
  const sends = host.server.of('/m/send')
  assert.equal(sends.length, 1)
  assert.equal(sends[0].body.kind, 'reply')
  assert.equal(sends[0].body.text, 'here you go')
  assert.match(out.result, /beta/)
})

test('send tool to someone else during the turn is a message; the reply still goes at turn end', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1'))
  await host.turn('t1', host.wrapped(text), 'final', {
    beforeEnd: () => host.tool('send', { to: 'gamma', text: 'fyi' }),
  })
  const sends = host.server.of('/m/send').map((r) => [r.body.to, r.body.kind])
  assert.deepEqual(sends, [
    ['gamma', 'message'],
    ['beta', 'reply'],
  ])
})

test('a turn started by a reply sends nothing back', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1', 'the answer is 4', 'beta', 'reply'))
  assert.equal(text, frameReply('beta', 'the answer is 4'))
  await host.turn('t1', host.wrapped(text), 'noted')
  assert.equal(host.server.of('/m/send').length, 0)
})

test("the person's own turn sends nothing", async () => {
  const host = await started()
  await host.turn('t1', 'fix the bug', 'fixed')
  assert.equal(host.server.of('/m/send').length, 0)
})

test('subagent turns are ignored', async () => {
  const host = await started()
  const text = await delivered(host, msg('a1'))
  await host.emit('turn.start', { text: host.wrapped(text), turnId: 'sub', agentId: 'ag1' })
  await host.emit('turn.complete', { answer: 'x', turnId: 'sub', agentId: 'ag1', reason: 'answer' }, () => ({ text: 'x' }))
  await settle()
  assert.equal(host.server.of('/m/send').length, 0)
  await host.turn('t1', host.wrapped(text), 'real')
  assert.equal(lastSend(host).body.text, 'real')
})

// ---- session end ---------------------------------------------------------------------------

test('session.end clear: ends the old id and registers the new one at the next heartbeat', async () => {
  const host = await started()
  host.sessionId = 'S2'
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await settle()
  const regLoad = host.server.of('/m/register')[0].body.load_id
  assert.deepEqual(host.server.of('/m/end')[0].body, { session_id: 'S1', load_id: regLoad })
  assert.equal(host.children[0].killed, true)
  await host.advance(5000)
  const regs = host.server.of('/m/register')
  assert.equal(regs.at(-1).body.session_id, 'S2')
  assert.equal(regs.at(-1).body.load_id, regs[0].body.load_id)
  assert.equal(host.children.at(-1).argv[2], 'S2')
})

test('after /clear the new id registers without the old conversation title', async () => {
  const host = await started()
  host.files.set(host.transcript, '{"type":"ai-title","aiTitle":"Fix Parser","sessionId":"S1"}\n')
  await host.advance(5000)
  assert.equal(host.server.of('/m/event').filter((r) => r.body.type === 'title').length, 1)
  host.sessionId = 'S2'
  host.transcript = '/home/me/.claude/projects/w/S2.jsonl'
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  const reg = host.server.of('/m/register').at(-1)
  assert.equal(reg.body.session_id, 'S2')
  assert.equal(reg.body.title, undefined)
})

test('after /clear, an id still reporting the ended session is not registered again', async () => {
  const host = await started()
  host.files.set(host.transcript, '{"type":"ai-title","aiTitle":"Fix Parser","sessionId":"S1"}\n')
  await host.advance(5000)
  // $.session.id() still answers the old id for a moment after session.end
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  assert.equal(host.server.of('/m/register').filter((r) => r.body.session_id === 'S1').length, 1)
  assert.equal(host.server.of('/m/end').length, 1)
  host.sessionId = 'S2'
  host.transcript = '/home/me/.claude/projects/w/S2.jsonl'
  await host.advance(5000)
  const reg = host.server.of('/m/register').at(-1)
  assert.equal(reg.body.session_id, 'S2')
  assert.equal(reg.body.title, undefined)
})

test('clear S1 -> S2, then resume S1 in the same Claude: S1 registers again and receives', async () => {
  const host = await started()
  host.sessionId = 'S2'
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  assert.equal(host.server.of('/m/register').at(-1).body.session_id, 'S2')
  host.sessionId = 'S1'
  await host.emit('session.end', { reason: 'resume', sessionId: 'S2' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  assert.equal(host.server.of('/m/register').at(-1).body.session_id, 'S1')
  const child = host.children.at(-1)
  assert.equal(child.argv[2], 'S1')
  const before = host.submits.length
  child.push(msg('r1', 'back again'))
  await settle()
  assert.equal(host.submits.length, before + 1)
  assert.equal(host.submits.at(-1).text, frameMessage('beta', 'back again'))
})

test('session.start for an ended id clears the block', async () => {
  const host = await started()
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  const n = host.server.of('/m/register').length
  await host.emit('session.start', { cwd: host.cwd, surface: 'terminal', isInteractive: true }, (e) => ({ cwd: e.cwd }))
  await settle()
  assert.equal(host.server.of('/m/register').length, n + 1)
  assert.equal(host.server.of('/m/register').at(-1).body.session_id, 'S1')
})

test('session.end resume behaves like clear', async () => {
  const host = await started()
  host.sessionId = 'S3'
  await host.emit('session.end', { reason: 'resume', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await host.advance(5000)
  assert.equal(host.server.of('/m/register').at(-1).body.session_id, 'S3')
})

test('session.end exit: posts end and stops', async () => {
  const host = await started()
  await host.emit('session.end', { reason: 'prompt_input_exit', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  await settle()
  assert.equal(host.server.of('/m/end').length, 1)
  const before = host.server.requests.length
  await host.advance(20000)
  assert.equal(host.server.requests.length, before)
})

// ---- title -----------------------------------------------------------------------------------

test('a title change (generated, then /rename) posts /m/event type title', async () => {
  const host = await started()
  const tr = host.transcript
  host.files.set(tr, '{"type":"user","message":"hi"}\n{"type":"ai-title","aiTitle":"Парсер ревью","sessionId":"S1"}\n')
  await host.advance(5000)
  let titles = host.server.of('/m/event').filter((r) => r.body.type === 'title')
  assert.equal(titles.length, 1)
  assert.equal(titles[0].body.title, 'Парсер ревью')
  host.files.set(tr, host.files.get(tr) + '{"type":"custom-title","customTitle":"reviewer","sessionId":"S1"}\n')
  await host.emit('command.run', { command: 'rename', args: 'reviewer', origin: { kind: 'composer' } }, () => ({ text: '' }))
  await settle()
  titles = host.server.of('/m/event').filter((r) => r.body.type === 'title')
  assert.equal(titles.length, 2)
  assert.equal(titles[1].body.title, 'reviewer')
  // a later generated title does not override the person's own
  host.files.set(tr, host.files.get(tr) + '{"type":"ai-title","aiTitle":"Something else","sessionId":"S1"}\n')
  await host.advance(5000)
  assert.equal(host.server.of('/m/event').filter((r) => r.body.type === 'title').length, 2)
})

// ---- tools -------------------------------------------------------------------------------------

test('tools: sessions, name, tag; unknown tools pass through', async () => {
  const host = await started()
  const ls = await host.tool('sessions', {})
  assert.match(ls.result, /alpha.*this session/)
  assert.match(ls.result, /beta\s+codex\s+running/)
  assert.equal(host.server.of('/m/sessions')[0].query, 'session_id=S1')
  const nm = await host.tool('name', { name: 'reviewer' })
  assert.equal(nm.result, 'named reviewer')
  assert.ok(!host.statusLine)
  const tg = await host.tool('tag', { tags: { team: 'jsf' } })
  assert.match(tg.result, /team=jsf/)
  const other = await host.emit('tool.call', { tool: 'Bash', command: 'ls' }, () => ({ result: 'core' }))
  assert.equal(other.result, 'core')
})

test('tool errors come back as deny with the server message', async () => {
  const host = await started()
  host.server.routes['/m/send'] = () => ({ status: 400, body: { error: 'no session named nobody; live sessions: alpha' } })
  const r = await host.tool('send', { to: 'nobody', text: 'hi' })
  assert.match(r.deny, /no session named nobody/)
})

test('server moved to another port: the next heartbeat registers there at once', async () => {
  const host = await started()
  host.server.port = 4200
  host.server.restart()
  await host.advance(5000)
  const regs = host.server.of('/m/register')
  assert.equal(regs.length, 2)
  assert.ok(!host.statusLine)
})

test('server gone for good: status turns to not reachable', async () => {
  const host = await started()
  host.server.stop()
  host.onDetach = () => {}
  await host.advance(5000)
  assert.equal(host.statusLine, 'mailbox not reachable')
})

test('dialog open and closed are reported from session.state', async () => {
  const host = await started()
  await host.emit('session.state', { status: 'busy' })
  await host.emit('session.state', { status: 'waiting', waitingFor: 'permission prompt' })
  await host.emit('session.state', { status: 'busy' })
  await settle()
  const ev = host.server.of('/m/event').map((r) => r.body.type)
  assert.deepEqual(ev, ['dialog-open', 'dialog-closed'])
})

test('a healthy session shows no status line, and a cleared problem leaves none', async () => {
  const host = await started()
  host.server.renameOnTitle = (title) => title.toLowerCase().replace(/\s+/g, '-')
  host.files.set(host.transcript, '{"type":"ai-title","aiTitle":"Fix Parser","sessionId":"S1"}\n')
  await host.advance(5000)
  assert.equal(host.statusLine, undefined)
})

test('a problem that clears removes the status line instead of leaving it empty', async () => {
  const host = await started()
  host.server.stop()
  host.onDetach = () => {}
  await host.advance(5000)
  assert.equal(host.statusLine, 'mailbox not reachable')
  host.server.start()
  await host.advance(5000)
  await settle(100)
  assert.equal(host.statusLine, undefined)
})

test('after /clear, an unconfirmed report goes out under the session it belongs to', async () => {
  const host = await started()
  host.autoSubmit = (text) => ({ text })
  host.server.stop()
  host.onDetach = () => {}
  host.children[0].push(msg('a1'))
  await settle()
  host.sessionId = 'S2'
  await host.emit('session.end', { reason: 'clear', sessionId: 'S1' }, (e) => ({ sessionId: e.sessionId }))
  host.server.start()
  await host.advance(5000)
  await settle(100)
  const d = host.server.of('/m/delivery').filter((r) => r.body.message_id === 'a1')
  assert.ok(d.length >= 1)
  assert.equal(d.at(-1).body.session_id, 'S1')
  assert.equal(host.server.of('/m/register').at(-1).body.session_id, 'S2')
})

test('server unreachable: `daemon --detach` is not retried for 60 s after it failed', async () => {
  const host = await started()
  host.server.stop()
  host.onDetach = () => {}
  await host.advance(5000)
  const detaches = () => host.runs.filter((r) => r.argv[1] === 'daemon').length
  assert.equal(detaches(), 1)
  await host.advance(30000)
  assert.equal(detaches(), 1)
  await host.advance(35000)
  assert.equal(detaches(), 2)
})

test('turn.start does not wait for the server', async () => {
  const host = await started()
  let release
  const hold = new Promise((r) => (release = r))
  const fetch = host.$.http.fetch
  host.$.http.fetch = async (url, init) => {
    if (url.endsWith('/m/event')) await hold
    return fetch(url, init)
  }
  const r = await Promise.race([
    host.emit('turn.start', { text: 'hi', turnId: 't1' }, () => 'started'),
    new Promise((res) => setTimeout(() => res('blocked'), 50)),
  ])
  assert.equal(r, 'started')
  release()
})
