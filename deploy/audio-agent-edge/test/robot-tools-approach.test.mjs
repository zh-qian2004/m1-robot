import assert from 'node:assert/strict'
import test from 'node:test'

import {
  M1RobotTools, MVP_APPROACH_DURATION_MS,
} from '../bundle/examples/m1-robot/robot-tools.mjs'
import { DashboardClient } from '../bundle/examples/m1-robot/dashboard-client.mjs'

function dashboardFixture() {
  const calls = []
  return {
    calls,
    async motionCapabilities() {
      return {
        commands: [{
          id: 'move_forward',
          dashboard_enabled: true,
          interaction: 'hold',
        }],
      }
    },
    async currentState() {
      return {
        battery: { is_charging: false, on_charger_raw: 0, power: 80 },
        business: { is_on_car: 1 },
      }
    },
    async command(commandId, options) {
      calls.push({ commandId, options })
      return {
        accepted: true,
        request_id: 'approach-operation-1',
        command_id: commandId,
        duration_ms: options.durationMs,
      }
    },
    async setVolume(percent) {
      return { ok: true, supported: true, percent }
    },
  }
}

test('exposes an explicit approach-caller MVP tool when forward motion is available', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()

  const definition = tools.definitions().find(item => item.name === 'm1_approach_caller')
  assert.ok(definition)
  assert.match(definition.description, /过来/)
  assert.match(definition.description, /正前方/)
})

test('approach-caller performs one bounded forward move and reports MVP scope', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()

  const result = await tools.handle({
    name: 'm1_approach_caller',
    arguments: { reason: '用户叫机器人过来' },
  })

  assert.equal(result.status, 'completed')
  assert.equal(dashboard.calls.length, 1)
  assert.deepEqual(dashboard.calls[0], {
    commandId: 'move_forward',
    options: {
      reason: '用户叫机器人过来',
      durationMs: MVP_APPROACH_DURATION_MS,
    },
  })
  assert.equal(result.output.behavior, 'approach_caller_mvp')
  assert.equal(result.output.scope, 'single_caller_directly_ahead')
  assert.equal(result.output.direction, 'forward')
  assert.equal(result.output.duration_ms, MVP_APPROACH_DURATION_MS)
  assert.equal(result.output.automatic_stop, true)
  assert.equal(result.output.localization_used, false)
  assert.equal(result.output.precise_arrival_confirmed, false)
})

test('approach-caller refuses to claim success when the wheel base is not detected', async () => {
  const dashboard = dashboardFixture()
  dashboard.currentState = async () => ({
    battery: { is_charging: false, on_charger_raw: 0, power: 80 },
    business: { is_on_car: 0 },
  })
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()

  const result = await tools.handle({
    name: 'm1_approach_caller',
    arguments: { reason: '用户叫机器人过来' },
  })

  assert.equal(result.status, 'failed')
  assert.equal(result.error.code, 'robot_not_mounted')
  assert.equal(result.error.detail.executed, false)
  assert.equal(result.error.detail.blocked_by, 'wheel_base_not_ready')
  assert.equal(dashboard.calls.length, 0)
})

test('locomotion preflight can read a state response larger than the normal tool limit', async () => {
  const largeState = {
    battery: { is_charging: true, on_charger_raw: 2 },
    padding: 'x'.repeat(30_000),
  }
  const dashboard = new DashboardClient({
    baseUrl: 'http://dashboard.test',
    fetchImpl: async () => new Response(JSON.stringify(largeState), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  })

  assert.equal((await dashboard.currentState()).truncated, true)
  assert.deepEqual((await dashboard.locomotionState()).battery, largeState.battery)
})

test('volume tool accepts 60 percent and rejects values above it', async () => {
  const tools = new M1RobotTools({ dashboard: dashboardFixture() })
  await tools.initialize()

  const definition = tools.definitions().find(item => item.name === 'm1_set_volume')
  assert.equal(definition.inputSchema.properties.percent.maximum, 60)
  assert.deepEqual(await tools.handle({ name: 'm1_set_volume', arguments: { percent: 60 } }), {
    status: 'completed',
    output: { ok: true, supported: true, percent: 60 },
  })
  const rejected = await tools.handle({ name: 'm1_set_volume', arguments: { percent: 61 } })
  assert.equal(rejected.status, 'failed')
  assert.equal(rejected.error.code, 'echo_risk_volume_limit')
})
