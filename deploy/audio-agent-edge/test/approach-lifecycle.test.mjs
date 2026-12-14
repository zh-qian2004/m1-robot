import assert from 'node:assert/strict'
import test from 'node:test'

import { ApproachLifecycle, approachEventPayload } from '../bundle/examples/m1-robot/approach-lifecycle.mjs'

test('approach lifecycle only builds messages for terminal states', () => {
  const moving = approachEventPayload({
    operation_id: 'secret-operation-id', state: 'approaching', started: true,
    reason: 'internal_target_detail',
  })
  assert.equal(moving, null)

  const failed = approachEventPayload({
    operation_id: 'secret-operation-id', state: 'failed', started: true,
    reason: 'business_state_unavailable', blocking_reasons: ['scan_stale'],
    physical_stop_confirmed: true,
  })
  assert.match(failed.text, /我已经停下了/)
  assert.match(failed.text, /底盘状态信息未能及时更新/)
  assert.doesNotMatch(failed.text, /business_state_unavailable|scan_stale|secret-operation-id/)
})

test('lost target and unconfirmed stop have distinct final speech', () => {
  const result = { operation_id: 'same', state: 'failed', reason: 'native_target_unavailable' }
  const before = approachEventPayload(result)
  const lost = approachEventPayload({ ...result, started: true, physical_stop_confirmed: true })
  assert.equal(before.event_id, lost.event_id)
  assert.match(before.text, /「这次没能确认要靠近的人。」/)
  assert.match(lost.text, /「刚才跟丢了，我已经停下了。」/)
  assert.doesNotMatch(lost.text, /正在找|继续找/)

  const unconfirmed = approachEventPayload({ ...result, state: 'stop_unconfirmed',
    reason: 'physical_stop_unconfirmed' })
  assert.match(unconfirmed.text, /底盘停稳还没有确认/)
  assert.doesNotMatch(unconfirmed.text, /我已经停下了/)
})

test('ambiguous FullPlan feedback does not claim the caller was lost', () => {
  const event = approachEventPayload({
    operation_id: 'approach-recovery-failed', state: 'failed', started: true,
    reason: 'native_target_not_found', physical_stop_confirmed: true,
  })
  assert.match(event.text, /「这次没能靠近。我已经停下了。」/)
})

test('a background approach stays silent until a confirmed arrival', async () => {
  const events = []
  const initial = { operation_id: 'operation-1', state: 'approaching', started: true }
  let status = initial
  const dashboard = {
    async approachStatus() { return status },
  }
  const lifecycle = new ApproachLifecycle({
    dashboard,
    publishEvent: async event => { events.push(event); return { accepted: true } },
    schedule: () => null,
  })
  await lifecycle.startup(initial)
  await lifecycle.poll('operation-1')
  assert.deepEqual(events, [])

  status = { ...initial, state: 'stopping' }
  await lifecycle.poll('operation-1')
  assert.deepEqual(events, [])

  status = { ...initial, state: 'arrived', completion_confirmed: true }
  await lifecycle.poll('operation-1')
  await lifecycle.poll('operation-1')

  assert.equal(events.length, 1)
  assert.match(events[0].text, /「我到了。」/)
  lifecycle.close()
})
