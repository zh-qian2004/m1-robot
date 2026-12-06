import assert from 'node:assert/strict'
import test from 'node:test'

import { ExpressionBridge } from '../bundle/examples/m1-robot/expression-bridge.mjs'

function makeBridge(options = {}) {
  return new ExpressionBridge({
    dashboard: { expression: async () => ({ accepted: true }) },
    ...options,
  })
}

test('wake shows thinking while the audio output channel is preparing', () => {
  const expressions = makeBridge()
  expressions.setSleeping(true)
  expressions.setAudioPreparing(true)
  assert.equal(expressions.snapshot().state, 'sleeping')

  expressions.setSleeping(false)
  assert.equal(expressions.snapshot().state, 'thinking')

  expressions.setAudioPreparing(false)
  assert.equal(expressions.snapshot().state, 'idle')
})

test('sleep animation belongs only to the explicit sleep state', () => {
  const expressions = makeBridge()
  expressions.observeGateway({ type: 'voice.state', state: 'sleeping' })
  assert.equal(expressions.snapshot().state, 'idle')

  expressions.observeGateway({ type: 'voice.sleep', state: 'sleeping' })
  assert.equal(expressions.snapshot().state, 'sleeping')
  expressions.ready()
  assert.equal(expressions.snapshot().state, 'sleeping')

  expressions.observeGateway({ type: 'voice.sleep', state: 'awake' })
  assert.equal(expressions.snapshot().state, 'idle')
  expressions.observeGateway({ type: 'voice.state', state: 'listening' })
  assert.equal(expressions.snapshot().state, 'listening')
  expressions.stop()
})

test('sleep and disconnect clear a pending audio loading expression', () => {
  const expressions = makeBridge()
  expressions.setAudioPreparing(true)
  expressions.setSleeping(true)
  expressions.setSleeping(false)
  assert.equal(expressions.snapshot().state, 'idle')

  expressions.setAudioPreparing(true)
  expressions.disconnected()
  assert.equal(expressions.snapshot().state, 'offline')
})

test('audio output status drives and clears the loading expression', () => {
  const expressions = makeBridge()
  expressions.observeComponentStatus({ component: 'audio_input', state: 'connecting' })
  assert.equal(expressions.snapshot().state, 'idle')

  for (const state of ['connecting', 'starting']) {
    expressions.observeComponentStatus({ component: 'audio_output', state })
    assert.equal(expressions.snapshot().state, 'thinking')
  }

  for (const state of ['preconnected', 'ready', 'playing', 'idle', 'ended', 'cancelled',
    'error', 'preconnect_error']) {
    expressions.observeComponentStatus({ component: 'audio_output', state })
    assert.equal(expressions.snapshot().state, 'idle')
    expressions.observeComponentStatus({ component: 'audio_output', state: 'connecting' })
  }
})

test('brief wake preconnect remains visible for one second without delaying audio', () => {
  let now = 1_000
  const expressions = makeBridge({ now: () => now })
  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnecting' })
  assert.equal(expressions.snapshot().state, 'thinking')

  now = 1_160
  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnected' })
  assert.equal(expressions.snapshot().state, 'thinking')
  now = 1_999
  assert.equal(expressions.snapshot().state, 'thinking')
  now = 2_000
  assert.equal(expressions.snapshot().state, 'idle')
  expressions.stop()
})

test('speech, sleep and connection failure override the minimum loading display', () => {
  let now = 1_000
  const expressions = makeBridge({ now: () => now })
  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnecting' })
  now = 1_100
  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnected' })
  expressions.observeGateway({ type: 'turn.started', turnId: 'turn-1' })
  assert.equal(expressions.snapshot().state, 'listening')

  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnecting' })
  expressions.observeComponentStatus({ component: 'audio_output', state: 'preconnect_error' })
  assert.equal(expressions.snapshot().state, 'listening')
  expressions.setSleeping(true)
  assert.equal(expressions.snapshot().state, 'sleeping')
  expressions.stop()
})

test('minimum loading display schedules the idle expression after its hold', async () => {
  const states = []
  const expressions = makeBridge({
    dashboard: { expression: async payload => {
      states.push(payload.state)
      return { accepted: true }
    } },
  })
  expressions.start()
  expressions.setAudioPreparing(true, { minimumMs: 25 })
  expressions.setAudioPreparing(false)
  await new Promise(resolve => setTimeout(resolve, 70))
  assert.ok(states.includes('thinking'))
  assert.equal(states.at(-1), 'idle')
  expressions.stop()
})
