import assert from 'node:assert/strict'
import test from 'node:test'

import { approachEventPayload } from '../bundle/examples/m1-robot/approach-lifecycle.mjs'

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
