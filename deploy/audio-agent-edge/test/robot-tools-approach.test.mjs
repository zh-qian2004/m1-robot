import assert from 'node:assert/strict'
import test from 'node:test'

import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'
import { DashboardClient, DashboardError } from '../bundle/examples/m1-robot/dashboard-client.mjs'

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
    async motionStatus() {
      return {
        command: {
          request_id: 'approach-operation-1', phase: 'completed',
          observation_result: 'observed_moving',
          motion_evidence: ['wheel telemetry indicates motion'],
        },
        robot: {
          locomotion_mode: 'wheeled', wheel_speed_applicable: true,
          left_wheel_speed: 0, right_wheel_speed: 0,
        },
      }
    },
    async approachPrelock(utterance) {
      calls.push({ prelock: utterance })
      return {
        schema: 'm1-caller-prelock/v1', status: 'locked',
        call_event_id: 'call-event-1',
        direction: {
          available: true, utterance_id: 'utterance-1', azimuth_deg: 34,
          frame: 'base_link', analysis_interval_mono: [10.1, 10.9],
        },
        target: {
          track_id: 7, bearing_deg: 31, distance_m: 1.7,
          position_base_m: { x: 1.45, y: 0.88 }, sequence: 'epoch:frame:scan',
          ignored_large_payload: 'x'.repeat(30_000),
        },
        vendor_preparation: { ignored: 'x'.repeat(30_000) },
        target_lock_verified: true, native_target_lock_verified: false,
        motion_ready: false, movement_requested: false, movement_started: false,
      }
    },
    async approachPerson(payload) {
      calls.push({ approach: payload })
      return {
        operation_id: 'approach-operation-1', state: 'approaching',
        accepted: true, started: true, completion_confirmed: false,
      }
    },
    async approachStatus(operationId) {
      return {
        operation_id: operationId, state: 'approaching', accepted: true,
        started: true, completion_confirmed: false,
        target: { track_id: 42 }, internal_planner_state: 'secret',
      }
    },
    async setVolume(percent) {
      return { ok: true, supported: true, percent }
    },
  }
}

function speakerFixture() {
  return {
    async approachUtterance({ turnId }) {
      return { status: 'ready', utterance: {
        session_id: 'session-1', turn_id: turnId,
        start_captured_mono: 10, end_captured_mono: 11,
        discontinuity: false,
      } }
    },
  }
}

function bindCallerTool(tools, args) {
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-1' })
  tools.observeGatewayEvent({
    type: 'tool.call', name: 'm1_approach_caller', callId: 'call-1',
    turnId: 'turn-1', status: 'received', arguments: args,
  })
}

test('exposes a front-hemisphere caller prelock tool when voice evidence is available', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const definition = tools.definitions().find(item => item.name === 'm1_approach_caller')
  assert.ok(definition)
  assert.match(definition.description, /过来/)
  assert.match(definition.description, /前半球/)
  assert.match(definition.description, /绝不静默退回固定向前/)
})

test('approach-caller acknowledges immediately and starts the caller-bound vendor path in background', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()
  const args = { reason: '用户叫机器人过来' }
  bindCallerTool(tools, args)

  const result = await tools.handle({
    name: 'm1_approach_caller',
    arguments: args,
  })

  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'searching')
  assert.equal(result.output.started, false)
  const completed = await tools.approachCallerForTurn({
    turnId: 'turn-1', reason: 'join background caller job',
  })
  assert.equal(dashboard.calls.length, 1)
  assert.equal(dashboard.calls[0].approach.utterance.turn_id, 'turn-1')
  // Dashboard owns the default; the voice entry must not override it.
  assert.equal(Object.hasOwn(dashboard.calls[0].approach, 'stop_distance_m'), false)
  assert.equal(completed.status, 'moving')
  assert.equal(completed.caller_found, true)
  assert.equal(completed.reason, null)
  assert.equal(Object.hasOwn(completed, 'operation_id'), false)
  assert.equal(Object.hasOwn(completed, 'state'), false)
  assert.equal(Object.hasOwn(completed, 'target'), false)
  assert.equal(completed.started, true)
  assert.equal(completed.completion_confirmed, false)
})

test('approach-caller tool result does not wait for speaker binding', async () => {
  const dashboard = dashboardFixture()
  let releaseBinding
  const speakers = {
    approachUtterance: () => new Promise(resolve => { releaseBinding = resolve }),
  }
  const tools = new M1RobotTools({ dashboard, speakers })
  await tools.initialize()
  const args = { reason: 'deferred caller evidence' }
  bindCallerTool(tools, args)

  const result = await tools.handle({ name: 'm1_approach_caller', arguments: args })
  assert.equal(result.output.status, 'searching')
  assert.equal(dashboard.calls.length, 0)

  releaseBinding((await speakerFixture().approachUtterance({ turnId: 'turn-1' })))
  const completed = await tools.approachCallerForTurn({ turnId: 'turn-1' })
  assert.equal(completed.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
})

test('deterministic intent starts the same caller-bound vendor path', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const result = await tools.approachCallerForTurn({
    turnId: 'turn-deterministic',
    reason: 'explicit voice request',
  })

  assert.equal(result.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
  assert.equal(dashboard.calls[0].approach.utterance.turn_id, 'turn-deterministic')
  assert.match(dashboard.calls[0].approach.client_request_id, /^approach-/u)

  const args = { reason: 'model selected the same approach tool' }
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-deterministic' })
  tools.observeGatewayEvent({ type: 'tool.call', name: 'm1_approach_caller', callId: 'late-call',
    turnId: 'turn-deterministic', status: 'received', arguments: args })
  await tools.handle({ name: 'm1_approach_caller', arguments: args })
  assert.equal(dashboard.calls.length, 1)
})

test('overlapping model and deterministic caller paths share one Dashboard request', async () => {
  const dashboard = dashboardFixture()
  let release
  dashboard.approachPerson = payload => new Promise(resolve => {
    dashboard.calls.push({ approach: payload })
    release = () => resolve({
      operation_id: 'approach-operation-shared', state: 'approaching',
      accepted: true, started: true, completion_confirmed: false,
    })
  })
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()
  const args = { reason: 'model selected approach' }
  bindCallerTool(tools, args)

  const model = tools.handle({ name: 'm1_approach_caller', arguments: args })
  const deterministic = tools.approachCallerForTurn({
    turnId: 'turn-1', reason: 'deterministic retry',
  })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(dashboard.calls.length, 1)
  release()

  const [modelResult, deterministicResult] = await Promise.all([model, deterministic])
  assert.equal(modelResult.output.status, 'searching')
  assert.equal(deterministicResult.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
})

test('overlapping model and local ASR paths share one turn-bound Dashboard request', async () => {
  const dashboard = dashboardFixture()
  let release
  dashboard.approachPerson = payload => new Promise(resolve => {
    dashboard.calls.push({ approach: payload })
    release = () => resolve({
      operation_id: 'approach-operation-local-shared', state: 'approaching',
      accepted: true, started: true, completion_confirmed: false,
    })
  })
  const speakers = speakerFixture()
  speakers.turnStore = {
    sessionId: 'session-1', now: () => 2_500,
    turns: [{ id: 'turn-shared', start: 1_700, end: 2_400,
      transcript_status: 'invalid', text: '' }],
    segments: [{ id: 'speaker-shared', startedReceivedAt: 1_600, endedReceivedAt: 2_300,
      audioComplete: true, capture: {
        audio_instance_id: 'audio-1', audio_start_sequence: 20, audio_end_sequence: 29,
        sequence_end_inclusive: true, audio_start_captured_mono: 10,
        audio_end_captured_mono: 11, audio_start_time_ms: 1_000, audio_end_time_ms: 2_000,
        audio_timing_available: true, audio_timing_source: 'capture_sequence',
        audio_timing_uncertainty_ms: 5, audio_rechunk_uncertainty_ms: 0,
        audio_upstream_latency_verified: true, audio_discontinuity: false,
      } }],
  }
  const tools = new M1RobotTools({ dashboard, speakers })
  await tools.initialize()
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-shared' })

  const model = tools.approachCallerForTurn({ turnId: 'turn-shared', reason: 'model path' })
  const local = tools.approachVisibleCaller({ reason: 'local ASR path' })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(dashboard.calls.length, 1)
  release()

  const [modelResult, localResult] = await Promise.all([model, local])
  assert.equal(modelResult.status, 'moving')
  assert.equal(localResult.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
})

test('deterministic retry recovers after the model call races caller evidence', async () => {
  const dashboard = dashboardFixture()
  let bindingCalls = 0
  const speakers = speakerFixture()
  const ready = speakers.approachUtterance
  speakers.approachUtterance = async value => {
    bindingCalls += 1
    return bindingCalls === 1
      ? { status: 'needs_target', reason: 'speaker_segment_not_ready' }
      : ready(value)
  }
  const tools = new M1RobotTools({ dashboard, speakers })
  await tools.initialize()
  const args = { reason: 'model selected approach before evidence was ready' }
  bindCallerTool(tools, args)

  const first = await tools.handle({ name: 'm1_approach_caller', arguments: args })
  assert.equal(first.output.status, 'searching')
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(dashboard.calls.length, 0)

  const retried = await tools.approachCallerForTurn({
    turnId: 'turn-1', reason: 'deterministic retry after evidence arrived',
  })
  assert.equal(retried.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
})

test('approach-caller without an exact current tool-call binding never falls back to moving', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const result = await tools.handle({
    name: 'm1_approach_caller',
    arguments: { reason: '用户叫机器人过来' },
  })

  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'not_found')
  assert.equal(result.output.reason, 'current_call_unavailable')
  assert.equal(dashboard.calls.length, 0)
})

test('background caller failure publishes one user-facing terminal update', async () => {
  const events = []
  const tools = new M1RobotTools({
    dashboard: dashboardFixture(), speakers: speakerFixture(),
    publishApproachEvent: async event => { events.push(event); return { accepted: true } },
  })
  await tools.initialize()
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-feedback' })
  tools.observeGatewayEvent({
    type: 'tool.call', name: 'm1_approach_caller', callId: 'call-feedback',
    turnId: 'turn-feedback', status: 'received', arguments: {},
  })
  tools.speakers.approachUtterance = async () => ({ status: 'unavailable' })

  await tools.handle({ name: 'm1_approach_caller', arguments: {} })
  await new Promise(resolve => setTimeout(resolve, 0))

  assert.equal(events.length, 1)
  assert.equal(events[0].delivery_hint, 'respond')
  assert.match(events[0].text, /movement failed/u)
})

test('associated approach accepts the requested 0.3 metre distance', async () => {
  const dashboard = dashboardFixture()
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()
  const args = { stop_distance_m: 0.3 }
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-1' })
  tools.observeGatewayEvent({ type: 'tool.call', name: 'm1_approach_person', callId: 'call-1',
    turnId: 'turn-1', status: 'received', arguments: args })
  const result = await tools.handle({ name: 'm1_approach_person', arguments: args })
  assert.equal(result.status, 'completed')
  assert.equal(dashboard.calls[0].approach.stop_distance_m, 0.3)
})

test('approach-caller converts charging rejection to one actionable public reason', async () => {
  const dashboard = dashboardFixture()
  dashboard.approachPerson = async () => {
    throw new DashboardError('charging_or_charger_state_unverified', 'internal detail', {
      detail: { sensors: { charger: 2 }, internal_state: 'blocked' },
    })
  }
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()
  const args = { reason: '过来' }
  bindCallerTool(tools, args)

  const result = await tools.handle({ name: 'm1_approach_caller', arguments: args })
  const completed = await tools.approachCallerForTurn({ turnId: 'turn-1', reason: 'join background rejection' })

  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'searching')
  assert.deepEqual(completed, {
    status: 'not_found', caller_found: false, started: false,
    completion_confirmed: false, reason: 'robot_on_charger',
    user_message_rule: 'Say only that you could not approach and stayed stopped. Mention the public reason only when actionable.',
  })
})

test('approach-caller falls back to bounded lateral and forward vendor moves when FullPlan head takeover fails', async () => {
  const dashboard = dashboardFixture()
  dashboard.motionCapabilities = async () => ({ commands: [
    { id: 'move_forward', dashboard_enabled: true, interaction: 'hold' },
    { id: 'strafe_right', dashboard_enabled: true, interaction: 'hold' },
  ] })
  dashboard.approachPerson = async () => {
    throw new DashboardError('head_tracking_busy', 'vendor head pose reset')
  }
  dashboard.visionStatus = async () => ({
    status: 'ok', processors: [{ id: 'object_detection', state: 'running' }],
  })
  dashboard.visionPeople = async () => ({
    available: true, stale: false, age_seconds: .1,
    result: { source_frame_sequence: 12, source_width: 960, source_height: 544, tracks: [{
      label: 'person', track_id: 7, track_state: 'confirmed', missed_frames: 0,
      confidence: .9, bbox_normalized: { x1: .62, y1: .1, x2: .9, y2: .9 },
    }] },
  })
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const result = await tools.approachCallerForTurn({ turnId: 'turn-fallback', reason: '过来' })

  assert.equal(result.status, 'moving')
  assert.equal(result.reason, 'coarse_visual_fallback')
  assert.equal(result.direction, 'strafe_right_then_forward')
  assert.equal(result.precise_arrival_confirmed, false)
  assert.equal(dashboard.calls.length, 2)
  assert.equal(dashboard.calls[0].commandId, 'strafe_right')
  assert.equal(dashboard.calls[0].options.durationMs, 700)
  assert.equal(dashboard.calls[1].commandId, 'move_forward')
  assert.equal(dashboard.calls[1].options.durationMs, 3_000)
})

test('accepted approach falls back after asynchronous sensor acquisition blocks before motion', async () => {
  const dashboard = dashboardFixture()
  dashboard.approachPerson = async payload => {
    dashboard.calls.push({ approach: payload })
    return {
      operation_id: 'approach-operation-acquiring', state: 'acquiring',
      accepted: true, started: false, completion_confirmed: false,
    }
  }
  dashboard.approachStatus = async operationId => ({
    operation_id: operationId, state: 'blocked', accepted: true, started: false,
    completion_confirmed: false, reason: 'range_history_unavailable',
  })
  dashboard.visionStatus = async () => ({
    status: 'ok', processors: [{ id: 'object_detection', state: 'running' }],
  })
  dashboard.visionPeople = async () => ({
    available: true, stale: false, age_seconds: .1,
    result: { source_frame_sequence: 15, source_width: 960, source_height: 544, tracks: [{
      label: 'person', track_id: 10, track_state: 'confirmed', missed_frames: 0,
      confidence: .9, bbox_normalized: { x1: .35, y1: .1, x2: .62, y2: .9 },
    }] },
  })
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const result = await tools.approachCallerForTurn({
    turnId: 'turn-accepted-fallback', reason: '过来',
  })

  assert.equal(tools.approachLifecycle.startupMs, 10_000)
  assert.equal(result.status, 'moving')
  assert.equal(result.reason, 'coarse_visual_fallback')
  assert.equal(result.direction, 'forward')
  assert.equal(dashboard.calls.length, 2)
  assert.equal(dashboard.calls[0].approach.utterance.turn_id, 'turn-accepted-fallback')
  assert.equal(dashboard.calls[1].commandId, 'move_forward')
  assert.equal(dashboard.calls[1].options.durationMs, 3_000)
})

test('head feedback gap after accepted acquisition uses the same bounded fallback', async () => {
  const dashboard = dashboardFixture()
  dashboard.approachPerson = async payload => {
    dashboard.calls.push({ approach: payload })
    return {
      operation_id: 'approach-operation-head-gap', state: 'acquiring',
      accepted: true, started: false, completion_confirmed: false,
    }
  }
  dashboard.approachStatus = async operationId => ({
    operation_id: operationId, state: 'blocked', accepted: true, started: false,
    completion_confirmed: false, reason: 'head_pose_feedback_gap',
  })
  dashboard.visionStatus = async () => ({
    status: 'ok', processors: [{ id: 'object_detection', state: 'running' }],
  })
  dashboard.visionPeople = async () => ({
    available: true, stale: false, age_seconds: .1,
    result: { source_frame_sequence: 16, source_width: 960, source_height: 544, tracks: [{
      label: 'person', track_id: 11, track_state: 'confirmed', missed_frames: 0,
      confidence: .9, bbox_normalized: { x1: .36, y1: .1, x2: .61, y2: .9 },
    }] },
  })
  const tools = new M1RobotTools({ dashboard, speakers: speakerFixture() })
  await tools.initialize()

  const result = await tools.approachCallerForTurn({
    turnId: 'turn-head-gap-fallback', reason: '过来',
  })

  assert.equal(result.status, 'moving')
  assert.equal(result.reason, 'coarse_visual_fallback')
  assert.equal(result.direction, 'forward')
  assert.equal(dashboard.calls.length, 2)
  assert.equal(dashboard.calls[1].commandId, 'move_forward')
})

test('local explicit approach intent moves toward the single stable visible caller', async () => {
  const dashboard = dashboardFixture()
  dashboard.motionCapabilities = async () => ({ commands: [
    { id: 'move_forward', dashboard_enabled: true, interaction: 'hold' },
    { id: 'strafe_right', dashboard_enabled: true, interaction: 'hold' },
  ] })
  dashboard.visionStatus = async () => ({
    status: 'ok', processors: [{ id: 'object_detection', state: 'running' }],
  })
  dashboard.visionPeople = async () => ({
    available: true, stale: false, age_seconds: .1,
    result: { source_frame_sequence: 14, source_width: 960, source_height: 544, tracks: [{
      label: 'person', track_id: 9, track_state: 'confirmed', missed_frames: 0,
      confidence: .9, bbox_normalized: { x1: .65, y1: .1, x2: .9, y2: .9 },
    }] },
  })
  const tools = new M1RobotTools({ dashboard })
  await tools.initialize()

  const result = await tools.approachVisibleCaller({ reason: 'local ASR recognized 过来' })

  assert.equal(result.status, 'moving')
  assert.equal(result.direction, 'strafe_right_then_forward')
  assert.equal(dashboard.calls.length, 2)
  assert.equal(dashboard.calls[0].commandId, 'strafe_right')
  assert.equal(dashboard.calls[0].options.durationMs, 700)
  assert.equal(dashboard.calls[1].commandId, 'move_forward')
  assert.equal(dashboard.calls[1].options.durationMs, 3_000)
})

test('local explicit approach intent reuses captured audio for the vendor FullPlan path', async () => {
  const dashboard = dashboardFixture()
  const now = 2_500
  const capture = {
    audio_instance_id: 'audio-1', audio_start_sequence: 20, audio_end_sequence: 29,
    sequence_end_inclusive: true, audio_start_captured_mono: 10,
    audio_end_captured_mono: 11, audio_start_time_ms: 1000, audio_end_time_ms: 2000,
    audio_timing_available: true, audio_timing_source: 'capture_sequence',
    audio_timing_uncertainty_ms: 5, audio_rechunk_uncertainty_ms: 0,
    audio_upstream_latency_verified: true, audio_discontinuity: false,
  }
  const speakers = { turnStore: {
    sessionId: 'session-1', now: () => now,
    turns: [{ id: 'turn-local', start: 1700, end: 2400,
      transcript_status: 'invalid', text: '' }],
    segments: [{ id: 'speaker-local', startedReceivedAt: 1600, endedReceivedAt: 2300,
      audioComplete: true, capture }],
  } }
  const tools = new M1RobotTools({ dashboard, speakers })
  await tools.initialize()
  tools.observeGatewayEvent({ type: 'turn.started', turnId: 'turn-local' })

  const result = await tools.approachVisibleCaller({ reason: 'local ASR recognized 过来' })

  assert.equal(result.status, 'moving')
  assert.equal(dashboard.calls.length, 1)
  assert.equal(dashboard.calls[0].approach.utterance.turn_id, 'turn-local')
  assert.equal(dashboard.calls[0].approach.utterance.binding_method,
    'local_explicit_command_unique_overlapping_turn_segment')
})

test('approach status query also hides operation and sensor internals', async () => {
  const tools = new M1RobotTools({ dashboard: dashboardFixture() })
  await tools.initialize()

  const result = await tools.handle({
    name: 'm1_get_approach_status', arguments: { operation_id: 'operation-1' },
  })

  assert.equal(result.output.status, 'moving')
  assert.equal(Object.hasOwn(result.output, 'operation_id'), false)
  assert.equal(Object.hasOwn(result.output, 'target'), false)
  assert.equal(Object.hasOwn(result.output, 'internal_planner_state'), false)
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
