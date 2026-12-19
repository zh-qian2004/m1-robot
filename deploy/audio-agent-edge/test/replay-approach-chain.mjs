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
const { ApproachToolContext } = await import(moduleUrl('approach-context.mjs'))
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
  'dashboard/src/interaction_ros.py', 'dashboard/src/approach_ros.py',
  'dashboard/config/dashboard.json', 'dashboard/tests/approach_replay_bridge.py']) {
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
  const recorded = fixture.cases.at(-1)
  for (const saved of fixture.cases) {
    const turn = saved.turns.find(item => item.id === saved.turnId)
    let now = turn.start
    const context = new ApproachToolContext({ now: () => now })
    context.observe({ type: 'turn.started', turnId: turn.id })
    now = turn.end
    context.observe({ type: 'transcript.final', role: 'user', turnId: turn.id, text: turn.text })
    now = saved.now
    assert.deepEqual(context.currentViewUtterance(saved.turnId, saved.sessionId), {
      session_id: saved.sessionId, turn_id: saved.turnId, selection_mode: 'current_view',
      command_received_time_ms: turn.end,
    })
    report.cases.push({ name: saved.id, scope: 'recorded_gateway_turn', status: 'ready' })
  }
  const context = new ApproachToolContext({ now: () => recorded.now })
  const event = { type: 'turn.started', turnId: recorded.turnId }
  context.observe(event)
  context.clear()
  context.observe(event, { replayed: true })
  assert.equal(context.currentViewUtterance(recorded.turnId, recorded.sessionId), null)
  report.cases.push({ name: 'restart_ignores_replayed_turn', scope: 'gateway_restart', status: 'passed' })

  // Exercise the live caller route with factory arrival, missing acquisition,
  // and loss after the FullPlan session starts.
  for (const scenario of ['arrival', 'native_missing', 'target_lost', 'fullplan_failed']) {
    const reset = await bridge.request('POST', '/__replay/reset', {
      scenario, start_mono: recorded.segments.at(-1).capture.audio_end_captured_mono + 1,
    })
    assert.equal(reset.status, 200, JSON.stringify(reset))
    let now = recorded.now
    const events = []
    const dashboard = new DashboardClient({ baseUrl: 'http://offline.invalid', fetchImpl: bridge.fetch.bind(bridge) })
    // Startup failures publish directly. Later outcomes use the lifecycle observer.
    const publishEvent = async event => { events.push(event); return { accepted: true } }
    const lifecycle = new ApproachLifecycle({ dashboard, now: () => now, publishEvent,
      delay: async ms => { now += ms }, schedule: () => null, unschedule: () => {} })
    const tools = new M1RobotTools({ dashboard, approachLifecycle: lifecycle, publishApproachEvent: publishEvent,
      speakers: {
        turnStore: { sessionId: recorded.sessionId },
      } })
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
      assert.equal(final.perception_mode, 'vendor_polar')
      assert.equal(details.physical_success_evidence, false)
      assert.equal(details.search_replays.length, 0)
      assert.equal(details.profile_id, null)
      assert.equal(details.perception, null)
      assert.equal(details.native_calls[0].action, 'prepare_perception')
      assert.equal(details.native_calls.filter(call => call.action === 'release_preparation').length, 1)
      if (scenario === 'arrival') {
        assert.equal(final.state, 'arrived', JSON.stringify({ final, details }))
        assert.equal(final.started, true)
        assert.equal(final.completion_confirmed, true)
        assert.equal(final.physical_stop_confirmed, true)
        assert.equal(final.native_feedback, 11)
        assert.equal(final.target.source, '/audio_track/polar_target')
        assert.ok(events.some(event => event.text.includes('「我到了。」')) || startup.status === 'arrived')
      } else if (scenario === 'fullplan_failed') {
        assert.equal(final.state, 'failed', JSON.stringify(final))
        assert.equal(final.reason, 'native_start_unconfirmed')
        assert.equal(final.started, false)
        assert.equal(final.completion_confirmed, false)
        assert.ok(details.native_calls.some(call => call.action === 'FullPlan.start'))
        assert.ok(events.some(event => event.text.includes('厂家运动服务未确认启动，尚未确认开始靠近。')))
      } else {
        assert.equal(final.completion_confirmed, false)
        const missing = scenario === 'native_missing'
        assert.equal(final.state, missing ? 'blocked' : 'failed', JSON.stringify({ final, details }))
        assert.equal(final.reason, 'native_target_unavailable')
        assert.equal(details.native_calls.some(call => call.action === 'FullPlan.start'), !missing)
        assert.equal(details.motion_calls.some(call => call.action === 'MOTION_STOP'), !missing)
        const speech = missing ? '这次没能确认要靠近的人。' : '刚才跟丢了，我已经停下了。'
        assert.ok(events.some(event => event.text.includes(`「${speech}」`)), JSON.stringify({
          events, started: final.started, person_observed: final.person_observed,
          physical_stop_confirmed: final.physical_stop_confirmed,
        }))
      }
      assert.equal(events.length, 1, JSON.stringify(events))
      const speech = events[0].text.replace('尚未确认开始靠近。', '')
      assert.ok(!/正在过去|开始靠近|sensor_time|lidar|FullPlan|operation_id/.test(speech))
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
