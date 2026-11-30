import assert from 'node:assert/strict'
import test from 'node:test'

import { DashboardClient } from '../bundle/examples/m1-robot/dashboard-client.mjs'
import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'


test('sequence tool exposes safe actions and submits them in one request', async () => {
  const calls = []
  const dashboard = {
    async motionCapabilities() {
      return { commands: [
        { id: 'head_up', dashboard_enabled: true, interaction: 'trigger', confirmation: 'none' },
        { id: 'move_forward', dashboard_enabled: true, interaction: 'hold', confirmation: 'none' },
        { id: 'move_backward', dashboard_enabled: true, interaction: 'hold', confirmation: 'none' },
        { id: 'wave_hand', dashboard_enabled: true, interaction: 'trigger', confirmation: 'none' },
      ] }
    },
    async sequence(steps, options) {
      calls.push({ steps, options })
      return {
        accepted: true, sequence_id: 'sequence-1', state: 'running',
        completion_confirmed: false, current_step_index: 0,
        steps: steps.map((step, index) => ({ index, ...step, state: index ? 'pending' : 'running' })),
      }
    },
  }
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()
  const definition = tools.definitions().find(item => item.name === 'm1_execute_sequence')
  const singleDefinition = tools.definitions().find(item => item.name === 'm1_execute_action')

  assert.deepEqual(definition.inputSchema.properties.steps.items.properties.action_id.enum,
    ['head_up', 'move_backward', 'move_forward', 'wave_hand'])
  assert.equal(definition.response_on_success, 'none')
  assert.match(definition.description, /必须只调用一次本工具/)
  assert.match(definition.description, /禁止拆成多个 m1_execute_action/)
  assert.match(singleDefinition.description, /必须只调用一次 m1_execute_sequence/)
  const handled = await tools.handle({
    name: 'm1_execute_sequence',
    arguments: { steps: [
      { action_id: 'move_forward', duration_ms: 700 },
      { action_id: 'move_backward', duration_ms: 700 },
    ] },
  })

  assert.equal(handled.status, 'completed')
  assert.equal(handled.output.sequence_id, 'sequence-1')
  assert.equal(handled.output.execution_state, 'running')
  assert.equal(calls.length, 1)
  assert.deepEqual(calls[0].steps, [
    { action_id: 'move_forward', duration_ms: 700 },
    { action_id: 'move_backward', duration_ms: 700 },
  ])
})


test('Dashboard client posts a sequence and reads its status', async () => {
  const requests = []
  const fetchImpl = async (url, options) => {
    requests.push({ url: String(url), options })
    return new Response(JSON.stringify({ accepted: true, sequence_id: 'sequence-1' }), {
      status: 200, headers: { 'content-type': 'application/json' },
    })
  }
  const client = new DashboardClient({ baseUrl: 'http://dashboard.local', fetchImpl })

  await client.sequence([{ action_id: 'head_up' }, { action_id: 'wave_hand' }], {
    reason: 'demo', clientRequestId: 'client-1',
  })
  await client.motionSequenceStatus('sequence-1')

  assert.equal(requests[0].url, 'http://dashboard.local/api/motion/sequence')
  assert.deepEqual(JSON.parse(requests[0].options.body), {
    steps: [{ action_id: 'head_up' }, { action_id: 'wave_hand' }],
    reason: 'demo', client_request_id: 'client-1',
  })
  assert.equal(requests[1].url,
    'http://dashboard.local/api/motion/sequence/status?sequence_id=sequence-1')
})
