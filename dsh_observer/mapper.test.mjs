import test from 'node:test'
import assert from 'node:assert/strict'
import { mapEvent } from './mapper.mjs'

const session = { id: 's1', header: { cwd: 'D:/work' } }

test('turn/start is forwarded as a content-free task-start signal', () => {
  const payload = mapEvent(session, {
    type: 'turn/start', seq: 1, time: 1000, data: { prompt: 'CANARY' },
  })
  assert.equal(payload.event, 'turn_start')
  assert.equal(payload.event_id, 's1:1')
  assert.equal('prompt' in payload, false)
  assert.equal(JSON.stringify(payload).includes('CANARY'), false)
})

test('turn/end remains a completion boundary', () => {
  const payload = mapEvent(session, {
    type: 'turn/end', seq: 2, time: 2000,
    data: { reason: { kind: 'completed' } },
  })
  assert.equal(payload.event, 'turn_end')
})
