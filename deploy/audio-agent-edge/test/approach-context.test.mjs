import assert from 'node:assert/strict'
import test from 'node:test'

import { ApproachToolContext, resolveApproachUtterance } from '../bundle/examples/m1-robot/approach-context.mjs'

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

function rangedCapture(start, end, startMono, endMono) {
  return {
    ...capture(start), audio_end_sequence: end,
    audio_start_captured_mono: startMono, audio_end_captured_mono: endMono,
    audio_start_time_ms: startMono * 1000, audio_end_time_ms: endMono * 1000,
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

test('local explicit command binds captured audio even when provider transcript is invalid', () => {
  const result = resolveApproachUtterance({
    turns: [{ id: 'current', start: 1700, end: 2400,
      transcript_status: 'invalid', text: '' }],
    segments: [{ id: 'speaker-current', startedReceivedAt: 1600, endedReceivedAt: 2300,
      audioComplete: true, capture: capture(20) }],
    sessionId: 'session-1', turnId: 'current', now: 2500,
    requireTranscript: false,
  })

  assert.equal(result.status, 'ready')
  assert.equal(result.utterance.speaker_turn_id, 'speaker-current')
  assert.equal(result.utterance.binding_method,
    'local_explicit_command_unique_overlapping_turn_segment')
})

test('ignores an unfinished speaker segment orphaned by an earlier Agent restart', () => {
  const result = resolveApproachUtterance({
    turns: [
      { id: 'previous', start: 4000, end: 5000, transcript_status: 'valid', text: 'previous' },
      { id: 'current', start: 20_000, end: 21_000, transcript_status: 'valid', text: 'approach' },
    ],
    segments: [
      { id: 'orphan', startedReceivedAt: 1000, capture: capture(1) },
      { id: 'speaker-current', startedReceivedAt: 19_800, endedReceivedAt: 20_900,
        audioComplete: true, capture: capture(20) },
    ],
    sessionId: 'session-1', turnId: 'current', now: 21_500,
  })

  assert.equal(result.status, 'ready')
  assert.equal(result.utterance.speaker_turn_id, 'speaker-current')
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

test('a persisted unfinished Gateway turn does not block a new complete command after restart', () => {
  const result = resolveApproachUtterance({
    turns: [
      { id: 'orphan-turn', start: 1000, end: null, transcript_status: 'pending', text: '' },
      { id: 'current', start: 20_000, end: 21_000, transcript_status: 'valid', text: '过来' },
    ],
    segments: [{ id: 'speaker-current', startedReceivedAt: 19_800, endedReceivedAt: 20_900,
      audioComplete: true, capture: capture(20) }],
    sessionId: 'session-1', turnId: 'current', now: 21_500,
  })

  assert.equal(result.status, 'ready')
  assert.equal(result.utterance.turn_id, 'current')
  assert.equal(result.utterance.speaker_turn_id, 'speaker-current')
})

test('a recent unfinished Gateway turn still prevents an ambiguous command binding', () => {
  const result = resolveApproachUtterance({
    turns: [
      { id: 'pending-turn', start: 19_000, end: null, transcript_status: 'pending', text: '' },
      { id: 'current', start: 20_000, end: 21_000, transcript_status: 'valid', text: '过来' },
    ],
    segments: [{ id: 'speaker-current', startedReceivedAt: 19_800, endedReceivedAt: 20_900,
      audioComplete: true, capture: capture(20) }],
    sessionId: 'session-1', turnId: 'current', now: 21_500,
  })

  assert.equal(result.status, 'needs_target')
  assert.equal(result.reason, 'ambiguous_utterance_audio')
})

test('an older completed Gateway turn that really overlaps the command remains ambiguous', () => {
  const result = resolveApproachUtterance({
    turns: [
      { id: 'long-turn', start: 1000, end: 20_500, transcript_status: 'valid', text: 'earlier speech' },
      { id: 'current', start: 20_000, end: 21_000, transcript_status: 'valid', text: '过来' },
    ],
    segments: [{ id: 'speaker-current', startedReceivedAt: 19_800, endedReceivedAt: 20_900,
      audioComplete: true, capture: capture(20) }],
    sessionId: 'session-1', turnId: 'current', now: 21_500,
  })

  assert.equal(result.status, 'needs_target')
  assert.equal(result.reason, 'ambiguous_utterance_audio')
})

test('merges adjacent speaker segments that uniquely overlap one command turn', () => {
  const result = resolveApproachUtterance({
    turns: [{ id: 'current', start: 1500, end: 3100, transcript_status: 'valid', text: '到我这边来' }],
    segments: [
      { id: 'speaker-a', startedReceivedAt: 1200, endedReceivedAt: 2200,
        audioComplete: true, capture: rangedCapture(100, 149, 1, 2) },
      { id: 'speaker-b', startedReceivedAt: 2250, endedReceivedAt: 3000,
        audioComplete: true, capture: rangedCapture(152, 189, 2.06, 2.82) },
    ],
    sessionId: 'session-1', turnId: 'current', now: 3200,
  })

  assert.equal(result.status, 'ready')
  assert.deepEqual(result.utterance.speaker_turn_ids, ['speaker-a', 'speaker-b'])
  assert.match(result.utterance.speaker_turn_id, /^merged-[0-9a-f]{24}$/)
  assert.equal(result.utterance.audio_start_sequence, 100)
  assert.equal(result.utterance.audio_end_sequence, 189)
  assert.equal(result.utterance.binding_method, 'contiguous_unique_overlapping_turn_segments')
})

test('fails closed instead of merging separated speaker segments', () => {
  const result = resolveApproachUtterance({
    turns: [{ id: 'current', start: 1000, end: 5000, transcript_status: 'valid', text: '过来' }],
    segments: [
      { id: 'speaker-a', startedReceivedAt: 1100, endedReceivedAt: 1900,
        audioComplete: true, capture: rangedCapture(100, 139, 1, 1.8) },
      { id: 'speaker-b', startedReceivedAt: 3000, endedReceivedAt: 3900,
        audioComplete: true, capture: rangedCapture(200, 244, 3, 3.9) },
    ],
    sessionId: 'session-1', turnId: 'current', now: 5100,
  })

  assert.equal(result.status, 'needs_target')
  assert.equal(result.reason, 'ambiguous_utterance_audio')
})

test('reports incomplete capture metadata instead of throwing while merging', () => {
  const result = resolveApproachUtterance({
    turns: [{ id: 'current', start: 1000, end: 2400, transcript_status: 'valid', text: '过来' }],
    segments: [
      { id: 'speaker-a', startedReceivedAt: 1100, endedReceivedAt: 1800,
        audioComplete: true, capture: rangedCapture(100, 139, 1, 1.8) },
      { id: 'speaker-b', startedReceivedAt: 1850, endedReceivedAt: 2300,
        audioComplete: true },
    ],
    sessionId: 'session-1', turnId: 'current', now: 2500,
  })

  assert.equal(result.status, 'needs_target')
  assert.equal(result.reason, 'capture_timing_incomplete')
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
