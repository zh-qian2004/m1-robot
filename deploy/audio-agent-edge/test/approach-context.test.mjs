import assert from 'node:assert/strict'
import test from 'node:test'

import { ApproachToolContext } from '../bundle/examples/m1-robot/approach-context.mjs'

test('current-view commands require a current unexpired turn and are invalidated by reset', () => {
  let now = 1_000
  const context = new ApproachToolContext({ now: () => now })
  context.observe({ type: 'turn.started', turnId: 'turn-1' })
  assert.equal(context.currentViewUtterance('turn-1', 'session-1').selection_mode, 'current_view')
  assert.equal(context.currentViewUtterance('other-turn', 'session-1'), null)
  assert.equal(context.currentViewUtterance('turn-1', ''), null)
  now = 11_001
  assert.equal(context.currentViewUtterance('turn-1', 'session-1'), null)
  context.observe({ type: 'turn.started', turnId: 'turn-2' })
  assert.equal(context.currentViewUtterance('turn-1', 'session-1'), null)
  context.clear()
  assert.equal(context.currentViewUtterance('turn-2', 'session-1'), null)
})
