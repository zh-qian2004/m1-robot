import assert from 'node:assert/strict'
import test from 'node:test'

import { SpeakerTurnStore } from '../bundle/examples/m1-robot/speaker-turn-store.mjs'


test('ephemeral speaker candidates do not rewrite the turn snapshot', () => {
  const store = new SpeakerTurnStore()
  let writes = 0
  store.save = () => { writes += 1 }

  assert.equal(store.speakerEvent({
    type: 'speaker.identity.localized_candidate',
    speaker_id: 'owner',
    confidence: 0.7,
  }), false)
  assert.equal(store.speakerEvent({
    type: 'speaker.identity.provisional',
    speaker_turn_id: 'turn-1',
    speaker_id: 'owner',
  }), false)
  assert.equal(writes, 0)

  assert.equal(store.speakerEvent({
    type: 'speaker.turn.started',
    speaker_turn_id: 'turn-1',
    occurred_at: 1,
  }), true)
  assert.equal(writes, 1)
})
