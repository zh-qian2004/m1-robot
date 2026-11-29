import assert from 'node:assert/strict'
import test from 'node:test'

import { ApproachLifecycle, approachEventPayload } from '../bundle/examples/m1-robot/approach-lifecycle.mjs'

test('approach lifecycle messages expose only user-relevant transitions', () => {
  const moving = approachEventPayload({
    operation_id: 'secret-operation-id', state: 'approaching', started: true,
    reason: 'internal_target_detail',
  })
  assert.match(moving.text, /开始靠近/)
  assert.doesNotMatch(moving.text, /secret-operation-id|approaching|internal_target_detail/)

  const failed = approachEventPayload({
    operation_id: 'secret-operation-id', state: 'failed', started: true,
    reason: 'vendor_target_mismatch', blocking_reasons: ['scan_stale'],
  })
  assert.match(failed.text, /已经停下/)
  assert.doesNotMatch(failed.text, /vendor_target_mismatch|scan_stale|secret-operation-id/)
})

test('a background startup publishes the first confirmed movement transition', async () => {
  const events = []
  const dashboard = {
    async approachStatus(operationId) {
      return { operation_id: operationId, state: 'approaching', started: true }
    },
  }
  const lifecycle = new ApproachLifecycle({
    dashboard,
    publishEvent: async event => { events.push(event); return { accepted: true } },
    schedule: () => null,
  })
  const initial = { operation_id: 'operation-1', state: 'approaching', started: true }

  await lifecycle.startup(initial, { startedReported: false })
  await lifecycle.poll('operation-1')

  assert.equal(events.length, 1)
  assert.match(events[0].text, /开始靠近/)
  lifecycle.close()
})
