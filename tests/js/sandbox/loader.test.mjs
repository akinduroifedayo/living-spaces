import './env.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import vm from 'node:vm'
import { spaceLoader, projectResolver } from '../../../src/guest/loader.mjs'

const tick = () => new Promise(resolve => setImmediate(resolve))
function loaderFixture(files = [], scripts = []) {
  const events = new Map()
  const messages = []
  const timers = []
  const parent = {}
  const element = tag => ({ tag, attributes: [], style: {}, children: [], setAttribute(k, v) { this[k] = v }, append(...nodes) { this.children.push(...nodes) }, replaceChildren(...nodes) { this.children = nodes } })
  const document = {
    head: element('head'), body: element('body'),
    documentElement: element('html'), querySelector() { return null },
    createElement: element,
    addEventListener: (name, cb) => events.set(name, cb)
  }
  const window = { parent, addEventListener: (name, cb) => events.set(name, cb), removeEventListener: name => events.delete(name) }
  const port = { postMessage: message => messages.push(structuredClone(message)), close() { this.closed = true } }
  const DOMParser = class {
    parseFromString() {
      return { title: '', documentElement: element('html'), head: { childNodes: [] },
        body: { attributes: [], childNodes: [] }, querySelectorAll: selector => selector === 'script' ? scripts : [] }
    }
  }
  const context = vm.createContext({ window, document, DOMParser, Map, Set, Error, TypeError, Promise, Object, JSON, String, Uint8Array, Blob, URL, atob, console: Object.fromEntries(['log', 'info', 'warn', 'error', 'debug', 'trace', 'dir', 'table', 'assert'].map(level => [level, () => {}])), setInterval(fn, ms) { timers.push({ fn, ms }); return timers.length }, clearInterval() {} })
  vm.runInContext(`(${spaceLoader.toString()})((${projectResolver.toString()})())`, context)
  events.get('message')({ source: parent, data: { type: 'space-boot', v: 1, grants: ['data'], bundle: { space: { id: 'fixture', name: 'Fixture' }, rev: 3, manifest: { entry: 'index.html' }, files } }, ports: [port] })
  return { api: window.space, port, messages, events, timers, document, context }
}
const reply = (f, message, result) => f.port.onmessage({ data: { v: 1, id: message.id, ok: true, result } })

test('quiet entry reports its lifecycle before any diagnostics timer callback', async () => {
  for (const [files, lifecycle] of [
    [[{ path: 'index.html', mime: 'text/html', text: '<main>pixels</main>' }], 'loaded'],
    [[], 'failed']
  ]) {
    const f = loaderFixture(files)
    await tick()
    assert.equal(f.messages.length, 1)
    assert.equal(f.messages[0].op, 'log')
    assert.equal(f.messages[0].args.lifecycle, lifecycle)
    reply(f, f.messages[0], { stored: f.messages[0].args.entries.length })
    await tick()
    assert.equal(f.messages.length, 1, 'acknowledgement does not resend the lifecycle')
  }
})

test('entry completion waits for an in-flight batch then reports lifecycle once', async () => {
  for (const response of ['stored', 'throttled', 'busy', 'not_granted']) {
    const script = { attributes: [{ name: 'type', value: 'module' }], type: 'module', textContent: 'export {}', remove() {} }
    const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '' }], [script])
    vm.runInContext('console.warn("before load")', f.context)
    f.timers[0].fn()
    const first = f.messages[0]
    assert.equal(first.args.lifecycle, undefined)
    f.document.body.children.at(-1).onload()
    await tick()
    assert.equal(f.messages.length, 1, 'only one batch can be in flight')
    if (response === 'stored' || response === 'throttled') {
      reply(f, first, { stored: response === 'stored' ? first.args.entries.length : 0, throttled: response === 'throttled' })
    } else {
      f.port.onmessage({ data: { v: 1, id: first.id, ok: false, error: { code: response, message: response } } })
    }
    await tick()
    assert.equal(f.messages.length, response === 'not_granted' ? 1 : 2)
    if (response === 'not_granted') {
      f.timers[0].fn()
      assert.equal(f.messages.length, 1, 'terminal denial prevents lifecycle delivery too')
      continue
    }
    const lifecycle = f.messages[1]
    assert.equal(lifecycle.args.lifecycle, 'loaded')
    if (response === 'throttled') assert.deepEqual(lifecycle.args.entries, first.args.entries)
    if (response === 'busy') assert.equal(lifecycle.args.unconfirmed, first.args.entries.length)
    reply(f, lifecycle, { stored: 0, throttled: true })
    await tick()
    assert.equal(f.messages.length, 2, 'backpressure does not start an immediate retry loop')
    f.timers[0].fn()
    assert.equal(f.messages.length, 3)
    assert.equal(f.messages[2].args.lifecycle, 'loaded')
    reply(f, f.messages[2], { stored: f.messages[2].args.entries.length })
    await tick()
    f.timers[0].fn()
    assert.equal(f.messages.length, 3, 'acknowledged lifecycle is not resent')
  }
})

test('frame API translates collection methods into the frozen envelopes', async () => {
  const f = loaderFixture()
  const query = f.api.query('papers', { where: { status: 'reading' }, order: '-updated_at', limit: 10 })
  assert.deepEqual(f.messages[0], { v: 1, id: 1, op: 'data.query', args: { collection: 'papers', where: { status: 'reading' }, order: '-updated_at', limit: 10 } })
  reply(f, f.messages[0], { records: [{ id: 'demo' }], seq: 9, total: 1 })
  assert.deepEqual(await query, [{ id: 'demo' }])
  const operations = [
    ['data.get', () => f.api.get('papers', 'demo'), { collection: 'papers', id: 'demo' }],
    ['data.put', () => f.api.put('papers', 'demo', { note: 'demo' }, { baseRev: 2, merge: false }), { collection: 'papers', id: 'demo', data: { note: 'demo' }, base_rev: 2, merge: false }],
    ['data.delete', () => f.api.delete('papers', 'demo', { baseRev: 2 }), { collection: 'papers', id: 'demo', base_rev: 2 }],
    ['data.batch', () => f.api.batch([{ op: 'delete', collection: 'papers', id: 'demo', base_rev: 2 }]), { ops: [{ op: 'delete', collection: 'papers', id: 'demo', base_rev: 2 }] }],
    ['refresh', () => f.api.refresh(), {}], ['runs.list', () => f.api.runs(), {}]
  ]
  for (const [op, invoke, args] of operations) {
    const result = invoke()
    const message = f.messages.at(-1)
    assert.equal(message.op, op)
    assert.deepEqual(message.args, args)
    reply(f, message, { confirmed: true })
    assert.deepEqual(await result, { confirmed: true })
  }
  assert.equal(f.api.meta.space.rev, 3)
  assert.equal(f.api.meta.space.id, 'fixture')
  assert.equal(f.api.field({ data: { x: 0, y: false, z: '' }, source: { x: 2, y: 2, z: 2 } }, 'x'), 0)
  assert.equal(f.api.field({ data: { x: null }, source: { x: 'source' } }, 'x'), 'source')
})
test('frame API throws SpaceError with conflict code and current record', async () => {
  const f = loaderFixture()
  const pending = f.api.put('papers', 'demo', { note: 'mine' }, { baseRev: 1 })
  f.port.onmessage({ data: { v: 1, id: 1, ok: false, error: { code: 'conflict', message: 'Changed elsewhere', current: { id: 'demo', rev: 2 } } } })
  await assert.rejects(pending, error => error.name === 'SpaceError' && error.code === 'conflict' && error.current.rev === 2)
})
test('frame events dispatch only v1 messages and unsubscribe removes listeners', () => {
  const f = loaderFixture()
  const changes = []
  const runs = []
  const unsubscribe = f.api.on('change', payload => changes.push(payload))
  f.api.on('run', run => runs.push(run))
  const event = { type: 'event', event: 'data.changed', payload: { seq: 1, changes: [] } }
  f.port.onmessage({ data: { v: 2, ...event } })
  f.port.onmessage({ data: { v: 1, ...event } })
  unsubscribe()
  f.port.onmessage({ data: { v: 1, ...event } })
  f.port.onmessage({ data: { v: 1, type: 'event', event: 'run.updated', payload: { status: 'running' } } })
  assert.equal(changes.length, 1)
  assert.equal(runs[0].status, 'running')
  assert.throws(() => f.api.on('unknown', () => {}), /Unknown/)
})
test('session.closed rejects pending and future operations without forwarding', async () => {
  const f = loaderFixture()
  const pending = f.api.get('papers', 'demo')
  f.port.onmessage({ data: { v: 1, type: 'event', event: 'session.closed', payload: { reason: 'closed by host' } } })
  await assert.rejects(pending, error => error.code === 'session_invalid')
  await assert.rejects(f.api.refresh(), error => error.code === 'session_invalid')
  assert.equal(f.messages.length, 1)
  assert.equal(f.port.closed, true)
})
test('missing entry produces a visible error screen and a bounded diagnostic', async () => {
  const f = loaderFixture()
  await tick()
  const panel = f.document.body.children[0]
  assert.equal(panel.role, 'alert')
  assert.equal(panel.children[0].textContent, 'This Space could not load')
  assert.equal(panel.children[1].textContent, 'Entry not found: index.html')
  assert.ok(f.timers[0].ms >= 500)
  f.timers[0].fn()
  const log = f.messages.at(-1)
  assert.equal(log.op, 'log')
  assert.ok(log.args.entries[0].msg.includes('Entry not found'))
  assert.equal(log.args.lifecycle, 'failed')
  assert.ok(Number.isInteger(log.id))
})
test('console, errors, rejected promises and CSP diagnostics share a fifty-entry batch', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  reply(f, f.messages.at(-1), { stored: f.messages.at(-1).args.entries.length })
  await tick()
  f.events.get('error')({ message: 'Public demo failure', filename: 'demo.js', lineno: 1 })
  f.events.get('unhandledrejection')({ reason: 'Public demo rejection' })
  f.events.get('securitypolicyviolation')({ effectiveDirective: 'connect-src', blockedURI: 'http://127.0.0.1:9/x' })
  vm.runInContext('for (let i = 0; i < 100; i++) console.log("public demo", i)', f.context)
  f.timers[0].fn()
  const batch = f.messages.at(-1)
  assert.equal(batch.args.entries.length, 50)
  assert.equal(batch.args.entries.at(-1).msg, 'Space log overflow: dropped 54 entries')
  assert.equal(batch.args.dropped, 54)
  assert.equal(batch.args.unconfirmed, 0)
  assert.ok(batch.args.entries.some(entry => entry.msg.includes('connect-src')))
  assert.ok(batch.args.entries.some(entry => entry.msg.includes('unhandled rejection')))
})

test('entry module scripts load from a blob URL so the browser fires load', async () => {
  const script = { attributes: [{ name: 'type', value: 'module' }], type: 'module', textContent: 'import "https://space.invalid/app.js"', remove() {} }
  const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '<main>Demo</main>' }], [script])
  await tick()
  const appended = f.document.body.children.at(-1)
  assert.equal(appended.type, 'module')
  assert.match(appended.src || '', /^blob:/, 'browsers fire no load event for inline module scripts')
  assert.equal(appended.textContent || '', '')
})

test('entry module scripts keep a non-relative src instead of replacing it with their inline text', async () => {
  const script = { attributes: [{ name: 'type', value: 'module' }, { name: 'src', value: 'https://cdn.example.test/app.js' }], type: 'module', textContent: '', remove() {} }
  const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '<main>Demo</main>' }], [script])
  await tick()
  const appended = f.document.body.children.at(-1)
  assert.equal(appended.type, 'module')
  assert.equal(appended.getAttribute ? appended.getAttribute('src') : appended.src, 'https://cdn.example.test/app.js')
})

test('successful entry reports loaded once after entry scripts settle', async () => {
  const script = { attributes: [{ name: 'type', value: 'module' }], type: 'module', textContent: 'export {}', remove() {} }
  const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '<main>Demo</main>' }], [script])
  await tick()
  f.timers[0].fn()
  assert.equal(f.messages.length, 0)
  f.document.body.children.at(-1).onload()
  await tick()
  f.timers[0].fn()
  const report = f.messages.at(-1)
  assert.deepEqual(report.args, { entries: [], dropped: 0, unconfirmed: 0, lifecycle: 'loaded' })
  reply(f, report, { stored: 0 })
  await tick()
  f.timers[0].fn()
  assert.equal(f.messages.length, 1)
  assert.equal(f.events.has('message'), false)
})

test('script failure reports failed with its existing loader message even after console flooding', async () => {
  const script = { attributes: [{ name: 'type', value: 'module' }], type: 'module', textContent: 'broken import', remove() {}, getAttribute() { return null } }
  const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '' }], [script])
  vm.runInContext('for (let i = 0; i < 60; i++) console.log("noise", i)', f.context)
  f.document.body.children.at(-1).onerror()
  await tick()
  f.timers[0].fn()
  const report = f.messages.at(-1)
  assert.equal(report.args.lifecycle, 'failed')
  assert.equal(report.args.entries.length, 50)
  assert.match(report.args.entries[0].msg, /Space failed to load:.*Script failed: entry module/s)
  assert.equal(report.args.dropped, 12)
})

test('uncaught errors after load report a cumulative fault count; handled console errors do not', async () => {
  const script = { attributes: [{ name: 'type', value: 'module' }], type: 'module', textContent: 'export {}', remove() {} }
  const f = loaderFixture([{ path: 'index.html', mime: 'text/html', text: '<main>Demo</main>' }], [script])
  await tick()
  f.document.body.children.at(-1).onload()
  await tick()
  f.timers[0].fn()
  assert.equal(f.messages.at(-1).args.lifecycle, 'loaded')
  assert.equal('faults' in f.messages.at(-1).args, false)
  reply(f, f.messages.at(-1), { stored: 0 })
  await tick()
  vm.runInContext('console.error("handled validation error")', f.context)
  f.timers[0].fn()
  assert.equal('faults' in f.messages.at(-1).args, false, 'console.error alone is not a fault')
  reply(f, f.messages.at(-1), { stored: 1 })
  await tick()
  f.events.get('error')({ error: new Error('render crashed'), message: 'render crashed', filename: 'app.js', lineno: 3 })
  f.events.get('unhandledrejection')({ reason: 'lost promise' })
  f.timers[0].fn()
  const report = f.messages.at(-1)
  assert.equal(report.args.faults, 2)
  assert.equal(report.args.entries.length, 2)
  reply(f, report, { stored: 2 })
  await tick()
  const sent = f.messages.length
  f.timers[0].fn()
  assert.equal(f.messages.length, sent, 'an acknowledged fault count is not resent')
})

test('throttled batches are resent with their entries, lifecycle and fault count, and are not counted as dropped', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  reply(f, f.messages.at(-1), { stored: f.messages.at(-1).args.entries.length })
  await tick()
  f.events.get('error')({ message: 'Public demo failure', filename: 'demo.js', lineno: 1 })
  f.timers[0].fn()
  const first = f.messages.at(-1)
  assert.equal(first.args.faults, 1)
  reply(f, first, { stored: 0, throttled: true })
  await tick()
  vm.runInContext('console.log("later entry")', f.context)
  f.timers[0].fn()
  const retry = f.messages.at(-1)
  assert.notEqual(retry.id, first.id)
  assert.deepEqual(retry.args.entries.slice(0, first.args.entries.length), first.args.entries)
  assert.equal(retry.args.entries.at(-1).msg, 'later entry')
  assert.equal(retry.args.dropped, 0)
  assert.equal(retry.args.faults, 1)
  assert.ok(!retry.args.entries.some(entry => entry.msg.startsWith('Space log overflow')))
  reply(f, retry, { stored: retry.args.entries.length })
  await tick()
  const sent = f.messages.length
  f.timers[0].fn()
  assert.equal(f.messages.length, sent, 'an acknowledged retry is not resent')
})

test('a throttled first batch resends its unacknowledged lifecycle and entries', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  const first = f.messages.at(-1)
  assert.equal(first.args.lifecycle, 'failed')
  reply(f, first, { stored: 0, throttled: true })
  await tick()
  f.timers[0].fn()
  const retry = f.messages.at(-1)
  assert.notEqual(retry.id, first.id)
  assert.equal(retry.args.lifecycle, 'failed')
  assert.deepEqual(retry.args.entries, first.args.entries)
  assert.equal(retry.args.dropped, 0)
  reply(f, retry, { stored: retry.args.entries.length })
  await tick()
  const sent = f.messages.length
  f.timers[0].fn()
  assert.equal(f.messages.length, sent, 'an acknowledged lifecycle is not resent')
})

test('repeated throttling of an overflowing batch never requeues the marker or inflates the drop count', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  reply(f, f.messages.at(-1), { stored: f.messages.at(-1).args.entries.length })
  await tick()
  vm.runInContext('for (let i = 0; i < 60; i++) console.log("n", i)', f.context)
  for (let attempt = 0; attempt < 3; attempt++) {
    f.timers[0].fn()
    const batch = f.messages.at(-1)
    assert.equal(batch.args.entries.length, 50)
    assert.equal(batch.args.entries.filter(entry => entry.msg.startsWith('Space log overflow')).length, 1)
    assert.equal(batch.args.entries.at(-1).msg, 'Space log overflow: dropped 11 entries')
    assert.equal(batch.args.entries[0].msg, 'n 0')
    assert.equal(batch.args.dropped, 11)
    if (attempt < 2) reply(f, batch, { stored: 0, throttled: true })
    else reply(f, batch, { stored: batch.args.entries.length })
    await tick()
  }
  const sent = f.messages.length
  f.timers[0].fn()
  assert.equal(f.messages.length, sent)
})

test('requeued throttled entries stay within the fifty-entry queue and count only real drops', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  reply(f, f.messages.at(-1), { stored: f.messages.at(-1).args.entries.length })
  await tick()
  vm.runInContext('for (let i = 0; i < 30; i++) console.log("a", i)', f.context)
  f.timers[0].fn()
  const first = f.messages.at(-1)
  vm.runInContext('for (let i = 0; i < 30; i++) console.log("b", i)', f.context)
  reply(f, first, { stored: 0, throttled: true })
  await tick()
  f.timers[0].fn()
  const retry = f.messages.at(-1)
  assert.equal(retry.args.entries.length, 50)
  assert.equal(retry.args.entries[0].msg, 'a 0')
  assert.equal(retry.args.entries.at(-1).msg, 'Space log overflow: dropped 11 entries')
  assert.equal(retry.args.dropped, 11)
})

test('failed sends report unconfirmed entries separately from known drops and bound in-flight batches', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  const first = f.messages.at(-1)
  vm.runInContext('for (let i = 0; i < 60; i++) console.log("noise", i)', f.context)
  f.timers[0].fn()
  assert.equal(f.messages.length, 1)
  f.port.onmessage({ data: { v: 1, id: first.id, ok: false, error: { code: 'blocked', message: 'Unavailable' } } })
  await tick()
  f.timers[0].fn()
  const retry = f.messages.at(-1)
  assert.equal(retry.args.lifecycle, 'failed')
  assert.equal(retry.args.unconfirmed, first.args.entries.length)
  assert.equal(retry.args.dropped, 11)
  assert.equal(retry.args.entries.length, 50)
})

test('a terminal not_granted reply stops log delivery instead of retrying every tick', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  assert.equal(f.messages.length, 1)
  const first = f.messages[0]
  assert.equal(first.op, 'log')
  f.port.onmessage({ data: { v: 1, id: first.id, ok: false, error: { code: 'not_granted', message: 'Approve logs in Permissions', capability: 'logs' } } })
  await tick()
  for (let i = 0; i < 5; i++) f.timers[0].fn()
  vm.runInContext('console.error("after denial")', f.context)
  for (let i = 0; i < 5; i++) f.timers[0].fn()
  assert.equal(f.messages.length, 1)
})

test('a transient log failure still retries', async () => {
  const f = loaderFixture()
  await tick()
  f.timers[0].fn()
  const first = f.messages[0]
  f.port.onmessage({ data: { v: 1, id: first.id, ok: false, error: { code: 'busy', message: 'Try again' } } })
  await tick()
  f.timers[0].fn()
  assert.equal(f.messages.length, 2)
  assert.equal(f.messages[1].op, 'log')
})

function anchorClick(f, href, extra = {}) {
  let prevented = false
  const anchor = { target: extra.target || '', getAttribute: name => name === 'href' ? href : null, hasAttribute: name => name === 'download' && !!extra.download }
  const event = { isTrusted: extra.isTrusted ?? true, target: { closest: () => anchor }, button: extra.button ?? 0, defaultPrevented: !!extra.defaultPrevented, preventDefault() { prevented = true; this.defaultPrevented = true } }
  f.events.get('click')(event)
  return prevented
}
test('activating an external source link keeps the Space in place and asks the host to open it', () => {
  const f = loaderFixture()
  for (const href of ['https://example.com/source', 'http://example.com/', 'file:///etc/hosts', 'data:text/plain,demo', 'relative/page.html']) {
    assert.equal(anchorClick(f, href), true, `${href} never navigates the Space`)
  }
  assert.equal(anchorClick(f, 'https://example.com/new-tab', { target: '_blank' }), true)
  assert.deepEqual(f.messages.map(m => [m.op, m.args]), [
    ['link.open', { url: 'https://example.com/source' }], ['link.open', { url: 'http://example.com/' }],
    ['link.open', { url: 'file:///etc/hosts' }], ['link.open', { url: 'data:text/plain,demo' }],
    ['link.open', { url: 'relative/page.html' }], ['link.open', { url: 'https://example.com/new-tab' }]
  ])
})
test('fragment, script, download and app-handled links keep their existing behaviour', () => {
  const f = loaderFixture()
  f.context.window.location = { hash: '' }
  assert.equal(anchorClick(f, '#/library'), true)
  assert.equal(f.context.window.location.hash, '/library')
  assert.equal(anchorClick(f, 'javascript:void(0)'), false)
  assert.equal(anchorClick(f, 'https://example.com/file.csv', { download: true }), false)
  assert.equal(anchorClick(f, 'https://example.com/', { defaultPrevented: true }), false)
  assert.equal(anchorClick(f, 'https://example.com/', { button: 1 }), false)
  assert.equal(anchorClick(f, 'https://example.com/scripted', { isTrusted: false }), true, 'a scripted click neither navigates nor asks the host')
  assert.deepEqual(f.messages.map(m => m.op), [])
})
test('a refused link is recorded in Space diagnostics instead of an unhandled rejection', async () => {
  const f = loaderFixture()
  await tick()
  reply(f, f.messages.at(-1), { stored: f.messages.at(-1).args.entries.length })
  await tick()
  anchorClick(f, 'file:///etc/hosts')
  f.port.onmessage({ data: { v: 1, id: f.messages.at(-1).id, ok: false, error: { code: 'invalid', message: 'Only https links can be opened' } } })
  await tick()
  f.timers[0].fn()
  const log = f.messages.at(-1)
  assert.ok(log.args.entries.some(entry => entry.level === 'warn' && /Link not opened: Only https links can be opened/.test(entry.msg)))
})
