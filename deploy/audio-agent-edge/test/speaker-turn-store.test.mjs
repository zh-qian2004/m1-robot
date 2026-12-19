import assert from 'node:assert/strict'
import test from 'node:test'

import { SpeakerTurnStore } from '../bundle/examples/m1-robot/speaker-turn-store.mjs'

test('temporary speaker IDs distinguish guests without claiming a verified identity', () => {
  const store = new SpeakerTurnStore()
  store.turns = [{ id: 'q', start: 1000, end: 2500 }]
  store.segments = [{ start: 1000, end: 2400, identity: {
    speaker_turn_id: 's', status: 'unknown', candidate_id: 'candidate-a', reason: 'low_score',
  } }]
  const result = store.query({}, { referenceTurnId: 'q' })
  assert.equal(result.candidate_id, 'candidate-a')
  assert.equal(result.status, 'unknown')
  assert.equal(result.speaker_id, null)
  store.segments.push({ start: 1200, end: 2450, identity: {
    speaker_turn_id: 't', status: 'unknown', candidate_id: 'candidate-b',
  } })
  assert.equal(store.query({}, { referenceTurnId: 'q' }).candidate_id, undefined)
})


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
