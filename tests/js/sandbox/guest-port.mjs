import assert from 'node:assert/strict'

export function guestPort(messages, lifecycle = 'loaded') {
  let initialLifecycle = true
  return {
    postMessage(message) {
      if (initialLifecycle && message.op === 'log' && message.args?.lifecycle !== undefined) {
        assert.ok(Number.isSafeInteger(message.id) && message.id > 0)
        assert.ok(Array.isArray(message.args.entries))
        assert.deepEqual(message, {
          v: 1, id: message.id, op: 'log',
          args: { entries: message.args.entries, dropped: 0, unconfirmed: 0, lifecycle }
        })
        initialLifecycle = false
        this.onmessage({ data: {
          v: 1, id: message.id, ok: true, result: { stored: message.args.entries.length }
        } })
        return
      }
      messages.push(structuredClone(message))
    },
    close() { this.closed = true }
  }
}
