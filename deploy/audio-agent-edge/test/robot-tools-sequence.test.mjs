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
        { id: 'move_forward', dashboard_enabled: true, interaction: 'trigger', confirmation: 'none' },
        { id: 'move_backward', dashboard_enabled: true, interaction: 'hold', confirmation: 'none' },
        { id: 'wave_hand', dashboard_enabled: true, interaction: 'trigger', confirmation: 'none' },
        { id: 'visual_get_on_car', dashboard_enabled: true, interaction: 'trigger', confirmation: 'none' },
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
  assert.deepEqual(singleDefinition.inputSchema.properties.action_id.enum, ['head_up', 'wave_hand'])
  assert.ok(tools.definitions().some(item => item.name === 'm1_mount_cart'))
  assert.equal(definition.response_on_success, 'none')
  assert.match(definition.description, /必须只调用一次本工具/)
  assert.match(definition.description, /禁止拆成多个 m1_execute_action/)
  assert.match(singleDefinition.description, /必须只调用一次 m1_execute_sequence/)
  const handled = await tools.handle({
    name: 'm1_execute_sequence',
    arguments: { steps: [
      { action_id: 'move_forward' },
      { action_id: 'move_backward' },
    ] },
  })

  assert.equal(handled.status, 'completed')
  assert.equal(handled.output.sequence_id, 'sequence-1')
  assert.equal(handled.output.execution_state, 'running')
  assert.equal(calls.length, 1)
  assert.deepEqual(calls[0].steps, [
    { action_id: 'move_forward', duration_ms: 3_000 },
    { action_id: 'move_backward', duration_ms: 3_000 },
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


test('move tool forwards a requested forward distance without a time stop', async () => {
  const calls = []
  const dashboard = {
    async motionCapabilities() {
      return { commands: [
        { id: 'move_forward', dashboard_enabled: true, interaction: 'hold', confirmation: 'none' },
        { id: 'strafe_left', dashboard_enabled: true, interaction: 'hold', confirmation: 'none' },
      ] }
    },
    async currentState() {
      return {
        battery: { is_charging: false, on_charger_raw: 0 },
        business: { is_on_car: 1 },
      }
    },
    async command(commandId, options) {
      calls.push({ commandId, options })
      return {
        accepted: true, request_id: 'distance-1', command_id: commandId,
        distance_m: options.distanceM, duration_ms: 10_000,
      }
    },
  }
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()
  const definition = tools.definitions().find(item => item.name === 'm1_move')
  assert.equal(definition.inputSchema.properties.distance_m.maximum, 3)

  const handled = await tools.handle({
    name: 'm1_move', arguments: { direction: 'forward', distance_m: 1 },
  })

  assert.equal(handled.status, 'completed')
  assert.deepEqual(calls, [{
    commandId: 'move_forward',
    options: { reason: 'qwen audio agent bounded move forward', distanceM: 1 },
  }])
  assert.equal(handled.output.distance_m, 1)
  assert.equal(handled.output.stop_basis, 'wheel_mileage')

  const rejected = await tools.handle({
    name: 'm1_move', arguments: { direction: 'strafe_left', distance_m: 0.5 },
  })
  assert.equal(rejected.status, 'failed')
  assert.equal(rejected.error.code, 'distance_not_supported')
})


test('Dashboard client includes distance_m in a motion command', async () => {
  const requests = []
  const client = new DashboardClient({
    baseUrl: 'http://dashboard.local',
    fetchImpl: async (url, options) => {
      requests.push({ url: String(url), options })
      return new Response(JSON.stringify({ accepted: true }), {
        status: 200, headers: { 'content-type': 'application/json' },
      })
    },
  })

  await client.command('move_forward', {
    reason: 'one metre', clientRequestId: 'distance-client-1', distanceM: 1,
  })

  assert.deepEqual(JSON.parse(requests[0].options.body), {
    command_id: 'move_forward', reason: 'one metre',
    client_request_id: 'distance-client-1', distance_m: 1,
  })
})
