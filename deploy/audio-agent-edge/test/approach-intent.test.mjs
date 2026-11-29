import assert from 'node:assert/strict'
import test from 'node:test'

import {
  ApproachIntentBridge,
  isExplicitApproachIntent,
} from '../bundle/examples/m1-robot/approach-intent.mjs'

test('explicit caller approach phrases are deterministic intents', () => {
  for (const text of ['过来', '到我这边来。', '请靠近我', '你能来我这里吗？', '你好 M1，快点过来找我']) {
    assert.equal(isExplicitApproachIntent(text), true, text)
  }
  for (const text of ['不要过来', '别靠近我', '你为什么不过来', '机器人走过来了', '到他那边去']) {
    assert.equal(isExplicitApproachIntent(text), false, text)
  }
})

test('a final explicit transcript starts the bound caller approach without model discretion', async () => {
  let scheduled
  const calls = []
  let completed
  const tools = { async approachCallerForTurn(value) { calls.push(value); return { status: 'moving' } } }
  const bridge = new ApproachIntentBridge({
    tools,
    setTimer: callback => { scheduled = callback; return 1 },
    clearTimer: () => {},
    onResult: value => { completed = value },
  })

  bridge.observe({ type: 'transcript.final', role: 'user', turnId: 'turn-2', content: '到我这边来。' })
  scheduled()
  await new Promise(resolve => setImmediate(resolve))

  assert.deepEqual(calls, [{
    turnId: 'turn-2', reason: 'explicit voice request to approach the current caller',
  }])
  assert.equal(completed.result.status, 'moving')
})

test('a model approach tool call keeps one delayed deterministic retry', async () => {
  const scheduled = new Map()
  let nextTimer = 0
  const cancelled = []
  const calls = []
  const bridge = new ApproachIntentBridge({
    tools: { approachCallerForTurn: async value => calls.push(value) },
    setTimer: (callback, delay) => {
      const id = ++nextTimer
      scheduled.set(id, { callback, delay })
      return id
    },
    clearTimer: id => { cancelled.push(id); scheduled.delete(id) },
  })
  bridge.observe({ type: 'transcript.final', role: 'user', turnId: 'turn-3', content: '靠近我' })
  bridge.observe({ type: 'tool.call', status: 'received', name: 'm1_approach_caller', turnId: 'turn-3' })
  assert.deepEqual(cancelled, [1])
  assert.equal(scheduled.get(2).delay, 3_000)
  scheduled.get(2).callback()
  await new Promise(resolve => setImmediate(resolve))

  assert.deepEqual(calls, [{
    turnId: 'turn-3', reason: 'explicit voice request to approach the current caller',
  }])
})

test('a tool call received before the final transcript retains the delayed retry', async () => {
  let scheduled
  const calls = []
  const bridge = new ApproachIntentBridge({
    tools: { approachCallerForTurn: async value => calls.push(value) },
    setTimer: (callback, delay) => { scheduled = { callback, delay }; return 1 },
    clearTimer: () => {},
  })

  bridge.observe({ type: 'tool.call', status: 'received', name: 'm1_approach_caller', turnId: 'turn-4' })
  bridge.observe({ type: 'transcript.final', role: 'user', turnId: 'turn-4', content: '靠近我' })
  assert.equal(scheduled.delay, 3_000)
  scheduled.callback()
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(calls.length, 1)
  assert.equal(calls[0].turnId, 'turn-4')
})

test('the separate associated-person tool still cancels caller fallback', async () => {
  let scheduled
  let cancelled = false
  const calls = []
  const bridge = new ApproachIntentBridge({
    tools: { approachCallerForTurn: async value => calls.push(value) },
    setTimer: callback => { scheduled = callback; return 1 },
    clearTimer: () => { cancelled = true },
  })

  bridge.observe({ type: 'transcript.final', role: 'user', turnId: 'turn-5', content: '靠近我' })
  bridge.observe({ type: 'tool.call', status: 'received', name: 'm1_approach_person', turnId: 'turn-5' })
  scheduled()
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(cancelled, true)
  assert.deepEqual(calls, [])
})

