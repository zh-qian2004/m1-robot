import { createHash } from 'node:crypto'

const TIMING_FIELDS = Object.freeze([
  'audio_instance_id', 'audio_start_sequence', 'audio_end_sequence', 'sequence_end_inclusive',
  'audio_start_captured_mono', 'audio_end_captured_mono', 'audio_start_time_ms', 'audio_end_time_ms',
  'audio_timing_available', 'audio_timing_source', 'audio_timing_uncertainty_ms',
  'audio_rechunk_uncertainty_ms', 'audio_upstream_latency_verified', 'audio_discontinuity',
])

export function captureTiming(event) {
  return Object.fromEntries(TIMING_FIELDS.filter(key => Object.hasOwn(event, key)).map(key => [key, event[key]]))
}

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]))
  }
  return value
}

function argumentsKey(value) { return JSON.stringify(canonical(value || {})) }

export class ApproachToolContext {
  constructor({ now = Date.now, maxAgeMs = 10_000 } = {}) {
    this.now = now
    this.maxAgeMs = maxAgeMs
    this.pending = new Map()
    this.turnId = ''
  }

  clear() { this.pending.clear(); this.turnId = '' }

  observe(event = {}, metadata = {}) {
    if (metadata.replayed) return
    if (event.type === 'turn.started') this.turnId = String(event.turnId || '')
    if (event.type !== 'tool.call'
      || !['m1_approach_person', 'm1_approach_caller'].includes(event.name)
      || !event.callId) return
    if (event.status !== 'received') { this.pending.delete(event.callId); return }
    if (!event.turnId) return
    this.pending.set(event.callId, { callId: event.callId, turnId: event.turnId,
      argumentsKey: argumentsKey(event.arguments), receivedAt: this.now() })
    while (this.pending.size > 32) this.pending.delete(this.pending.keys().next().value)
  }

  isCurrent(context) {
    return Boolean(context?.turnId && this.turnId === context.turnId
      && this.now() >= context.receivedAt && this.now() - context.receivedAt <= this.maxAgeMs)
  }

  take(args) {
    const key = argumentsKey(args)
    const matches = [...this.pending.values()].filter(item => item.argumentsKey === key && this.isCurrent(item))
    for (const item of matches) this.pending.delete(item.callId)
    return matches.length === 1 ? matches[0] : null
  }
}

const finite = value => typeof value === 'number' && Number.isFinite(value)
const needsTarget = (reason, extra = {}) => ({ status: 'needs_target', reason, started: false,
  completion_confirmed: false, ...extra })

export function resolveApproachUtterance({ turns = [], segments = [], sessionId, turnId,
  now = Date.now(), maxAgeMs = 10_000 } = {}) {
  const turn = turns.find(item => item.id === turnId)
  if (!turn) return needsTarget('utterance_turn_not_found')
  if (turn.transcript_status === 'pending' || !finite(turn.end)) return { status: 'pending', reason: 'utterance_not_complete' }
  if (turn.transcript_status !== 'valid' || !turn.text) return needsTarget('utterance_has_no_voice_evidence')
  if (!finite(turn.start) || now < turn.end || now - turn.end > maxAgeMs) return needsTarget('utterance_expired')
  // Speaker segmentation intentionally has a long pre-roll so it can retain
  // the beginning of speech.  That pre-roll must not be used to associate a
  // segment with an Agent turn: the previous robot TTS tail can otherwise be
  // selected together with the user's current utterance.  Both clocks below
  // are receive-time clocks in the audio-input process, so require actual
  // interval overlap and reject a segment that overlaps multiple turns.
  const matches = segments.map(segment => {
    if (!finite(segment.startedReceivedAt)) return null
    const segmentEnd = finite(segment.endedReceivedAt) ? segment.endedReceivedAt : now
    const possible = turns.filter(item => {
      if (!finite(item.start)) return false
      const itemEnd = finite(item.end) ? item.end : now
      return Math.min(segmentEnd, itemEnd) > Math.max(segment.startedReceivedAt, item.start)
    })
    return possible.some(item => item.id === turnId) ? { segment, possible } : null
  }).filter(Boolean)
  if (!matches.length) return { status: 'pending', reason: 'speaker_segment_not_ready' }
  if (matches.length !== 1 || matches[0].possible.length !== 1) return needsTarget('ambiguous_utterance_audio')
  const segment = matches[0].segment
  if (!segment.audioComplete) return { status: 'pending', reason: 'speaker_segment_not_complete' }
  const timing = segment.capture || {}
  const required = ['audio_instance_id', 'audio_start_sequence', 'audio_end_sequence', 'sequence_end_inclusive',
    'audio_start_captured_mono', 'audio_end_captured_mono', 'audio_start_time_ms', 'audio_end_time_ms',
    'audio_timing_available', 'audio_timing_source', 'audio_timing_uncertainty_ms',
    'audio_rechunk_uncertainty_ms', 'audio_upstream_latency_verified', 'audio_discontinuity']
  const missing = required.filter(key => !Object.hasOwn(timing, key))
  if (missing.length) return needsTarget('capture_timing_incomplete', { missing_fields: missing })
  if (timing.audio_timing_available !== true || !timing.audio_instance_id || !timing.audio_timing_source
    || !['audio_start_captured_mono', 'audio_end_captured_mono', 'audio_start_time_ms', 'audio_end_time_ms'].every(key => finite(timing[key]))
    || timing.audio_end_captured_mono < timing.audio_start_captured_mono
    || timing.audio_end_time_ms < timing.audio_start_time_ms
    || !Number.isSafeInteger(timing.audio_start_sequence) || !Number.isSafeInteger(timing.audio_end_sequence)
    || timing.audio_start_sequence < 0 || timing.audio_end_sequence < timing.audio_start_sequence
    || timing.sequence_end_inclusive !== true) return needsTarget('capture_timing_invalid')
  if (timing.audio_discontinuity !== false) return needsTarget('capture_audio_discontinuity')
  if (!finite(segment.endedReceivedAt) || now < segment.endedReceivedAt
    || now - segment.endedReceivedAt > maxAgeMs) return needsTarget('speaker_segment_expired')
  return { status: 'ready', utterance: {
    turn_id: turn.id, session_id: sessionId, speaker_turn_id: segment.id, ...timing,
    start_time_ms: timing.audio_start_time_ms, end_time_ms: timing.audio_end_time_ms,
    start_captured_mono: timing.audio_start_captured_mono, end_captured_mono: timing.audio_end_captured_mono,
    start_sequence: timing.audio_start_sequence, end_sequence: timing.audio_end_sequence,
    timing_source: timing.audio_timing_source, timing_uncertainty_ms: timing.audio_timing_uncertainty_ms,
    upstream_latency_verified: timing.audio_upstream_latency_verified,
    discontinuity: timing.audio_discontinuity, binding_method: 'unique_overlapping_turn_segment',
    turn_received_start_time_ms: turn.start, turn_received_end_time_ms: turn.end,
    association_tolerance_ms: { before: 0, after: 0 },
  } }
}

export function approachRequestId(sessionId, callId) {
  return `approach-${createHash('sha256').update(JSON.stringify([sessionId, callId])).digest('hex')}`
}
