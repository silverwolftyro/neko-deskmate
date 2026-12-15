import test from 'node:test'
import assert from 'node:assert/strict'
import { createSender } from './index.mjs'

const payload = { event_id: 's1:1', event: 'tool_use' }
const logger = () => ({ logger: { lines: [], warn(line) { this.lines.push(line) } } })

test('absent deskMate leaves DSH silent and drops facts without replay', async () => {
  const ctx = logger()
  let calls = 0
  const send = createSender(ctx, 'http://127.0.0.1:48921/hook/agent-event', 'CANARY-TOKEN', {
    fetchImpl: async () => { calls += 1; throw new Error('CANARY-NETWORK-DETAIL') },
  })
  await send(payload)
  await send(payload)
  assert.equal(calls, 2)
  assert.deepEqual(ctx.logger.lines, [])
})

test('backpressure drops new facts silently', async () => {
  const ctx = logger()
  let release
  let calls = 0
  const send = createSender(ctx, 'http://127.0.0.1:48921/hook/agent-event', 'token', {
    fetchImpl: () => {
      calls += 1
      if (calls > 1) return Promise.resolve({ ok: true })
      return new Promise((resolve) => { release = resolve })
    },
  })
  const first = send(payload)
  await send({ event_id: 's1:2', event: 'tool_result' })
  assert.equal(calls, 1)
  assert.deepEqual(ctx.logger.lines, [])
  release({ ok: true })
  await first
})

test('non-OK and timeout responses are silent', async () => {
  const ctx = logger()
  const send = createSender(ctx, 'http://127.0.0.1:48921/hook/agent-event', 'token', {
    fetchImpl: async () => ({ ok: false }),
  })
  await send(payload)
  assert.deepEqual(ctx.logger.lines, [])
})
