#!/usr/bin/env node
// Offline integration gate. No network, microphone, playback or robot transport.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import { dirname, resolve, join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '../../..')
const args = Object.fromEntries(process.argv.slice(2).reduce((pairs, item, index, all) => {
  if (item.startsWith('--')) pairs.push([item.slice(2), all[index + 1]])
  return pairs
}, []))
const source = resolve(args['source-directory'] || join(here, '../bundle/examples/m1-robot'))
const python = args.python || join(root, '.test-venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python')
const fixture = JSON.parse(await readFile(args.fixture || join(here, 'fixtures/approach-recorded-turns.json'), 'utf8'))
const moduleUrl = name => pathToFileURL(join(source, name)).href
const { resolveApproachUtterance } = await import(moduleUrl('approach-context.mjs'))
const { M1RobotTools } = await import(moduleUrl('robot-tools.mjs'))
const { DashboardClient } = await import(moduleUrl('dashboard-client.mjs'))
const { ApproachLifecycle } = await import(moduleUrl('approach-lifecycle.mjs'))

const report = {
  schema: 'm1-approach-integration/v1', source_directory: source,
  scope: 'Recorded utterance timing plus real software integration with simulated hardware. Not physical end-to-end acceptance.',
  network_requested: false, hardware_simulated: true, files: {}, cases: [],
}
for (const name of ['approach-context.mjs', 'robot-tools.mjs', 'dashboard-client.mjs', 'approach-lifecycle.mjs']) {
  report.files[name] = createHash('sha256').update(await readFile(join(source, name))).digest('hex')
}
for (const name of ['dashboard/src/main.py', 'dashboard/src/approach_person.py',
  'dashboard/src/approach_perception.py', 'dashboard/src/person_fusion.py',
  'dashboard/src/head_search.py', 'dashboard/src/head_tracking.py',
  'dashboard/config/dashboard.json', 'dashboard/data/approach-calibration.json']) {
  report.files[name] = createHash('sha256').update(await readFile(join(root, name))).digest('hex')
}

class Bridge {
  constructor() {
    this.nextId = 0
    this.pending = new Map()
    this.child = spawn(python, ['-u', join(root, 'dashboard/tests/approach_replay_bridge.py')], {
      cwd: root, stdio: ['pipe', 'pipe', 'pipe'], env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
    })
    this.errors = ''
    this.child.stderr.on('data', chunk => { this.errors = (this.errors + chunk).slice(-6000) })
    createInterface({ input: this.child.stdout }).on('line', line => {
      try {
        const response = JSON.parse(line)
        const pending = this.pending.get(response.id)
        if (!pending) return
        this.pending.delete(response.id)
        clearTimeout(pending.timer)
        pending.resolve(response)
      } catch (error) { this.fail(new Error(`Invalid bridge response: ${line}: ${error.message}`)) }
    })
    this.child.on('error', error => this.fail(error))
    this.child.on('exit', code => this.fail(new Error(`Replay bridge exited (${code}): ${this.errors}`)))
  }
  fail(error) {
    for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(error) }
    this.pending.clear()
  }
  request(method, path, body) {
    return new Promise((resolveRequest, reject) => {
      const id = ++this.nextId
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`Replay RPC timed out: ${path}: ${this.errors}`))
      }, 15000)
      this.pending.set(id, { resolve: resolveRequest, reject, timer })
      this.child.stdin.write(JSON.stringify({ id, method, path, body }) + '\n')
    })
  }
  async fetch(url, options) {
    const reply = await this.request(options.method, url.pathname + url.search,
      options.body === undefined ? undefined : JSON.parse(options.body))
    return new Response(JSON.stringify(reply.body), { status: reply.status,
      headers: { 'content-type': 'application/json' } })
  }
  close() { this.child.stdin.end(); this.child.kill() }
}

const bridge = new Bridge()
try {
  for (const saved of fixture.cases) {
    const binding = resolveApproachUtterance(saved)
    assert.equal(binding.status, 'ready', `${saved.id}: ${JSON.stringify(binding)}`)
    report.cases.push({ name: saved.id, scope: 'recorded_speech_timing', status: binding.status,
      binding_method: binding.utterance.binding_method, speaker_turn_ids: binding.utterance.speaker_turn_ids })
  }
  // Exercise persisted orphan state without changing the actual recorded cases.
  const recorded = fixture.cases.at(-1)
  const recovered = structuredClone(recorded)
  recovered.turns.unshift({ id: 'injected-pre-restart-turn', start: recorded.now - 60000,
    end: null, text: '', transcript_status: 'pending' })
  assert.equal(resolveApproachUtterance(recovered).status, 'ready', 'old Gateway turn survived restart')
  report.cases.push({ name: 'restart_with_orphan_turn', scope: 'recorded_timing_with_injected_fault', status: 'ready' })

  for (const scenario of ['arrival', 'target_lost', 'head_not_found',
    'zero_latency_receipts', 'zero_latency_target_lost', 'bounded_sweep', 'bounded_sweep_target_changed',
    'current_view_visual', 'current_view_visual_target_changed',
    'vendor_concurrent_visual', 'vendor_concurrent_visual_target_changed',
    'vendor_concurrent_visual_stop_reset', 'vendor_concurrent_visual_stop_reset_target_changed']) {
    const binding = resolveApproachUtterance(recorded)
    const reset = await bridge.request('POST', '/__replay/reset', {
      scenario, start_mono: binding.utterance.end_captured_mono + 1,
    })
    assert.equal(reset.status, 200, JSON.stringify(reset))
    let now = recorded.now
    const events = []
    const dashboard = new DashboardClient({ baseUrl: 'http://offline.invalid', fetchImpl: bridge.fetch.bind(bridge) })
    const lifecycle = new ApproachLifecycle({ dashboard, now: () => now,
      delay: async ms => { now += ms }, schedule: () => null, unschedule: () => {},
      publishEvent: async event => { events.push(event); return { accepted: true } } })
    const tools = new M1RobotTools({ dashboard, approachLifecycle: lifecycle,
      speakers: { approachUtterance: async ({ turnId }) => {
        assert.equal(turnId, recorded.turnId)
        return resolveApproachUtterance(recorded)
      } } })
    tools.approachContext.now = () => now
    try {
      await tools.initialize()
      tools.observeGatewayEvent({ type: 'turn.started', turnId: recorded.turnId })
      const arguments_ = { reason: 'offline recorded caller integration' }
      tools.observeGatewayEvent({ type: 'tool.call', name: 'm1_approach_caller', status: 'received',
        turnId: recorded.turnId, callId: `offline-${scenario}`, arguments: arguments_ })
      const initial = await tools.handle({ name: 'm1_approach_caller', arguments: arguments_ })
      assert.equal(initial.status, 'completed', JSON.stringify(initial))
      assert.equal(initial.output.status, 'searching', JSON.stringify(initial))
      // The voice-facing tool acknowledges immediately. Joining here waits
      // for the same background job without issuing a duplicate request.
      const startup = await tools.approachCallerForTurn({
        turnId: recorded.turnId, reason: 'offline replay joins background caller job',
      })
      for (let tick = 0; tick < 100 && lifecycle.observations.size; tick++) {
        now += 250
        for (const operationId of lifecycle.observations.keys()) await lifecycle.poll(operationId)
      }
      const final = await dashboard.approachStatus()
      const details = (await bridge.request('GET', '/__replay/report')).body
      if (['arrival', 'zero_latency_receipts', 'bounded_sweep',
        'current_view_visual', 'vendor_concurrent_visual', 'vendor_concurrent_visual_stop_reset'].includes(scenario)) {
        assert.equal(final.state, 'arrived', JSON.stringify({ final, details }))
        assert.equal(final.started, true)
        assert.equal(final.completion_confirmed, true)
        assert.equal(final.physical_stop_confirmed, true)
        assert.ok(events.some(event => event.text.includes('已经到达')) || startup.status === 'arrived')
      } else {
        assert.equal(final.completion_confirmed, false)
        assert.ok(['failed', 'blocked', 'cancelled'].includes(final.state), JSON.stringify({ final, details }))
        assert.ok(events.every(event => !event.text.includes('已经到达')))
        if (scenario === 'head_not_found') assert.equal(final.started, false)
      }
      if (/^(current_view|vendor_concurrent)_visual/.test(scenario)) {
        const stopReset = scenario.includes('_stop_reset')
        const source = stopReset ? 'calibrated_visual_centering' :
          scenario.startsWith('current_view') ? 'current_view_visual' : 'vendor_concurrent_visual'
        const replay = details.search_replays[0]
        assert.equal(replay.result.evidence_source, source)
        // The public lifecycle status intentionally projects a smaller
        // head-search summary; the full centering receipt remains in the
        // replay diagnostic only.
        for (const field of ['visual_evidence', 'vendor_started', 'timings', 'post_stop_correction', 'visual_checks']) {
          assert.deepEqual(final.head_search[field], replay.result[field])
        }
        assert.notEqual(replay.result.feedback, 5)
        assert.equal(details.physical_success_evidence, false)
        const headMoves = details.head_calls.filter(call => call.action === 'head_move')
        assert.equal(headMoves.length, stopReset ? 1 : 0)
        if (stopReset) {
          const correction = replay.result.post_stop_correction
          assert.equal(replay.result.visual_centering.commanded, true)
          assert.equal(replay.result.visual_centering.confirmed, true)
          assert.equal(correction.attempted, true)
          assert.equal(correction.confirmed, true)
          assert.equal(correction.head_before.pitch, -4.21)
          assert.equal(correction.target_pitch_deg, 25)
          assert.equal(headMoves[0].yaw, correction.target_yaw_deg)
          assert.ok(correction.elapsed_ms >= 600)
          assert.equal(replay.result.visual_evidence.track_id, 7)
        }
        const actionCalls = details.head_calls.filter(call => /HeadOnly\.(start|stop)/.test(call.action))
        if (scenario.startsWith('current_view')) {
          assert.equal(actionCalls.length, 0)
          assert.ok(replay.simulated_duration_ms < 2000)
        } else {
          assert.deepEqual(actionCalls.map(call => call.action), ['HeadOnly.start', 'HeadOnly.stop'])
          assert.equal(actionCalls[0].goal_id, actionCalls[1].goal_id)
          assert.ok(replay.simulated_duration_ms < (stopReset ? 15000 : 6000))
        }
        if (scenario.endsWith('_target_changed')) {
          assert.equal(final.started, false)
          assert.equal(final.reason, 'head_search_target_changed')
          assert.ok(details.native_calls.every(call => call.action !== 'FullPlan.start'))
        }
      }
      assert.ok(events.every(event => !/sensor_time|lidar|FullPlan|operation_id/.test(event.text)))
      report.cases.push({ name: scenario, scope: 'software_chain_simulated_hardware',
        initial: initial.output, final_state: final.state, reason: final.reason,
        completion_confirmed: final.completion_confirmed, lifecycle_events: events.map(event => event.text), details })
    } finally { tools.closeApproachObservation() }
  }
  report.passed = true
} catch (error) {
  report.passed = false
  report.error = error.stack
  process.exitCode = 1
} finally {
  bridge.close()
  if (args.output) await writeFile(args.output, JSON.stringify(report, null, 2) + '\n')
  console.log(JSON.stringify({ passed: report.passed, cases: report.cases.map(({ name, status, final_state }) => ({ name, status, final_state })),
    error: report.error, output: args.output }))
}
