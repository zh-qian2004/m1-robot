import assert from 'node:assert/strict'
import test from 'node:test'

import { resolveApproachUtterance } from '../bundle/examples/m1-robot/approach-context.mjs'

function capture(sequence = 10) {
  return {
    audio_instance_id: 'audio-1', audio_start_sequence: sequence,
    audio_end_sequence: sequence + 9, sequence_end_inclusive: true,
    audio_start_captured_mono: 10, audio_end_captured_mono: 11,
    audio_start_time_ms: 1000, audio_end_time_ms: 2000,
    audio_timing_available: true, audio_timing_source: 'capture_sequence',
    audio_timing_uncertainty_ms: 5, audio_rechunk_uncertainty_ms: 0,
    audio_upstream_latency_verified: true, audio_discontinuity: false,
  }
}

test('binds the segment that actually overlaps the current turn and ignores robot TTS pre-roll', () => {
  const turns = [
    { id: 'robot-tail', start: 500, end: 1200, transcript_status: 'valid', text: '好' },
    { id: 'current', start: 1700, end: 2400, transcript_status: 'valid', text: '到我这边来' },
  ]
  const segments = [
    { id: 'speaker-tail', startedReceivedAt: 700, endedReceivedAt: 1650,
      audioComplete: true, capture: capture(1) },
    { id: 'speaker-current', startedReceivedAt: 1600, endedReceivedAt: 2300,
      audioComplete: true, capture: capture(20) },
  ]

  const result = resolveApproachUtterance({
    turns, segments, sessionId: 'session-1', turnId: 'current', now: 2500,
  })

  assert.equal(result.status, 'ready')
  assert.equal(result.utterance.speaker_turn_id, 'speaker-current')
  assert.equal(result.utterance.binding_method, 'unique_overlapping_turn_segment')
  assert.deepEqual(result.utterance.association_tolerance_ms, { before: 0, after: 0 })
})

test('fails closed when one speaker segment overlaps two Agent turns', () => {
  const result = resolveApproachUtterance({
    turns: [
      { id: 'previous', start: 1000, end: 1700, transcript_status: 'valid', text: '好' },
      { id: 'current', start: 1650, end: 2300, transcript_status: 'valid', text: '过来' },
    ],
    segments: [{ id: 'merged', startedReceivedAt: 1200, endedReceivedAt: 2200,
      audioComplete: true, capture: capture() }],
    sessionId: 'session-1', turnId: 'current', now: 2400,
  })

  assert.equal(result.status, 'needs_target')
  assert.equal(result.reason, 'ambiguous_utterance_audio')
})

test('does not bind a segment that only falls inside the old pre-roll tolerance', () => {
  const result = resolveApproachUtterance({
    turns: [{ id: 'current', start: 4000, end: 4600, transcript_status: 'valid', text: '过来' }],
    segments: [{ id: 'old', startedReceivedAt: 1200, endedReceivedAt: 3900,
      audioComplete: true, capture: capture() }],
    sessionId: 'session-1', turnId: 'current', now: 4700,
  })

  assert.equal(result.status, 'pending')
  assert.equal(result.reason, 'speaker_segment_not_ready')
})
