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
    this.turnUpdatedAt = null
  }

  clear() {
    this.pending.clear()
    this.turnId = ''
    this.turnUpdatedAt = null
  }

  observe(event = {}, metadata = {}) {
    if (metadata.replayed) return
    if (event.type === 'turn.started') {
      this.turnId = String(event.turnId || '')
      this.turnUpdatedAt = this.now()
    }
    if (event.type === 'transcript.final' && event.role === 'user' && event.turnId === this.turnId) {
      this.turnUpdatedAt = this.now()
    }
    if (event.type !== 'tool.call'
      || !['m1_approach_person', 'm1_approach_caller'].includes(event.name)
      || !event.callId) return
    if (event.status !== 'received') { this.pending.delete(event.callId); return }
    if (!event.turnId) return
    if (event.turnId === this.turnId) this.turnUpdatedAt = this.now()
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

  currentViewUtterance(turnId, sessionId) {
    const now = this.now()
    if (!sessionId || !turnId || turnId !== this.turnId || !Number.isFinite(this.turnUpdatedAt)
      || now < this.turnUpdatedAt || now - this.turnUpdatedAt > this.maxAgeMs) return null
    return {
      session_id: sessionId, turn_id: turnId, selection_mode: 'current_view',
      command_received_time_ms: this.turnUpdatedAt,
    }
  }
}

const finite = value => typeof value === 'number' && Number.isFinite(value)
const needsTarget = (reason, extra = {}) => ({ status: 'needs_target', reason, started: false,
  completion_confirmed: false, ...extra })

const REQUIRED_CAPTURE_FIELDS = Object.freeze([
  'audio_instance_id', 'audio_start_sequence', 'audio_end_sequence', 'sequence_end_inclusive',
  'audio_start_captured_mono', 'audio_end_captured_mono', 'audio_start_time_ms', 'audio_end_time_ms',
  'audio_timing_available', 'audio_timing_source', 'audio_timing_uncertainty_ms',
  'audio_rechunk_uncertainty_ms', 'audio_upstream_latency_verified', 'audio_discontinuity',
])

function validateCapture(timing) {
  const missing = REQUIRED_CAPTURE_FIELDS.filter(key => !Object.hasOwn(timing, key))
  if (missing.length) return needsTarget('capture_timing_incomplete', { missing_fields: missing })
  if (timing.audio_timing_available !== true || !timing.audio_instance_id || !timing.audio_timing_source
    || !['audio_start_captured_mono', 'audio_end_captured_mono', 'audio_start_time_ms', 'audio_end_time_ms']
      .every(key => finite(timing[key]))
    || timing.audio_end_captured_mono < timing.audio_start_captured_mono
    || timing.audio_end_time_ms < timing.audio_start_time_ms
    || !Number.isSafeInteger(timing.audio_start_sequence) || !Number.isSafeInteger(timing.audio_end_sequence)
    || timing.audio_start_sequence < 0 || timing.audio_end_sequence < timing.audio_start_sequence
    || timing.sequence_end_inclusive !== true) return needsTarget('capture_timing_invalid')
  if (timing.audio_discontinuity !== false) return needsTarget('capture_audio_discontinuity')
  return null
}

function mergeCaptures(segments) {
  for (const segment of segments) {
    const error = validateCapture(segment.capture || {})
    if (error) return error
  }
  const ordered = [...segments].sort((left, right) => (
    left.capture.audio_start_sequence - right.capture.audio_start_sequence))
  const first = ordered[0].capture
  for (let index = 1; index < ordered.length; index++) {
    const previous = ordered[index - 1].capture
    const current = ordered[index].capture
    const gapFrames = current.audio_start_sequence - previous.audio_end_sequence - 1
    const monoGapMs = (current.audio_start_captured_mono - previous.audio_end_captured_mono) * 1000
    const wallGapMs = current.audio_start_time_ms - previous.audio_end_time_ms
    if (current.audio_instance_id !== first.audio_instance_id
      || current.audio_timing_source !== first.audio_timing_source
      || current.audio_upstream_latency_verified !== first.audio_upstream_latency_verified
      // The speaker VAD closes after roughly 360 ms of silence. Permit one
      // such boundary, but never bridge separate utterances or audio streams.
      || gapFrames > 25 || monoGapMs > 500 || wallGapMs > 500) {
      return needsTarget('ambiguous_utterance_audio')
    }
  }
  const last = ordered.at(-1).capture
  const uncertainty = ordered.map(item => item.capture.audio_timing_uncertainty_ms).filter(finite)
  const rechunk = ordered.map(item => item.capture.audio_rechunk_uncertainty_ms).filter(finite)
  return { status: 'ready', ordered, capture: {
    ...first,
    audio_start_sequence: first.audio_start_sequence,
    audio_end_sequence: last.audio_end_sequence,
    audio_start_captured_mono: first.audio_start_captured_mono,
    audio_end_captured_mono: last.audio_end_captured_mono,
    audio_start_time_ms: first.audio_start_time_ms,
    audio_end_time_ms: last.audio_end_time_ms,
    audio_timing_uncertainty_ms: uncertainty.length ? Math.max(...uncertainty) : null,
    audio_rechunk_uncertainty_ms: rechunk.length ? Math.max(...rechunk) : null,
  } }
}

export function resolveApproachUtterance({ turns = [], segments = [], sessionId, turnId,
  now = Date.now(), maxAgeMs = 10_000, requireTranscript = true } = {}) {
  const turn = turns.find(item => item.id === turnId)
  if (!turn) return needsTarget('utterance_turn_not_found')
  if (requireTranscript && (turn.transcript_status === 'pending' || !finite(turn.end))) {
    return { status: 'pending', reason: 'utterance_not_complete' }
  }
  if (requireTranscript && (turn.transcript_status !== 'valid' || !turn.text)) {
    return needsTarget('utterance_has_no_voice_evidence')
  }
  const turnReference = finite(turn.end) ? turn.end : turn.start
  if (!finite(turn.start) || !finite(turnReference)
    || now < turnReference || now - turnReference > maxAgeMs) return needsTarget('utterance_expired')
  // Speaker segmentation intentionally has a long pre-roll so it can retain
  // the beginning of speech.  That pre-roll must not be used to associate a
  // segment with an Agent turn: the previous robot TTS tail can otherwise be
  // selected together with the user's current utterance.  Both clocks below
  // are receive-time clocks in the audio-input process, so require actual
  // interval overlap and reject a segment that overlaps multiple turns.
  const matches = segments.map(segment => {
    if (!finite(segment.startedReceivedAt)) return null
    // An unfinished segment cannot survive an input/Agent restart: its closing
    // event will never arrive.  Do not let such an orphan overlap every later
    // voice turn forever.  A recent unfinished segment remains fail-closed so
    // normal in-flight speaker processing is still awaited.
    if (!finite(segment.endedReceivedAt)
      && (now < segment.startedReceivedAt || now - segment.startedReceivedAt > maxAgeMs)) return null
    const segmentEnd = finite(segment.endedReceivedAt) ? segment.endedReceivedAt : now
    const possible = turns.filter(item => {
      if (!finite(item.start)) return false
      // Gateway turns are persisted too. A restart or lost transcript event
      // can leave an old turn open just like an orphaned speaker segment;
      // it must not make every later, complete command look ambiguous.
      // Recent open turns still participate in the overlap check.
      if (!finite(item.end) && (now < item.start || now - item.start > maxAgeMs)) return false
      const itemEnd = finite(item.end) ? item.end : now
      return Math.min(segmentEnd, itemEnd) > Math.max(segment.startedReceivedAt, item.start)
    })
    return possible.some(item => item.id === turnId) ? { segment, possible } : null
  }).filter(Boolean)
  if (!matches.length) return { status: 'pending', reason: 'speaker_segment_not_ready' }
  if (matches.some(item => item.possible.length !== 1)) return needsTarget('ambiguous_utterance_audio')
  const matchedSegments = matches.map(item => item.segment)
  if (matchedSegments.some(segment => !segment.audioComplete)) {
    return { status: 'pending', reason: 'speaker_segment_not_complete' }
  }
  const merged = mergeCaptures(matchedSegments)
  if (merged.status !== 'ready') return merged
  const { ordered, capture: timing } = merged
  const endedReceivedAt = Math.max(...ordered.map(segment => segment.endedReceivedAt))
  if (!finite(endedReceivedAt) || now < endedReceivedAt
    || now - endedReceivedAt > maxAgeMs) return needsTarget('speaker_segment_expired')
  const speakerTurnIds = ordered.map(segment => segment.id)
  const speakerTurnId = speakerTurnIds.length === 1 ? speakerTurnIds[0]
    : `merged-${createHash('sha256').update(JSON.stringify(speakerTurnIds)).digest('hex').slice(0, 24)}`
  return { status: 'ready', utterance: {
    turn_id: turn.id, session_id: sessionId, speaker_turn_id: speakerTurnId,
    speaker_turn_ids: speakerTurnIds, ...timing,
    start_time_ms: timing.audio_start_time_ms, end_time_ms: timing.audio_end_time_ms,
    start_captured_mono: timing.audio_start_captured_mono, end_captured_mono: timing.audio_end_captured_mono,
    start_sequence: timing.audio_start_sequence, end_sequence: timing.audio_end_sequence,
    timing_source: timing.audio_timing_source, timing_uncertainty_ms: timing.audio_timing_uncertainty_ms,
    upstream_latency_verified: timing.audio_upstream_latency_verified,
    discontinuity: timing.audio_discontinuity,
    binding_method: `${requireTranscript ? '' : 'local_explicit_command_'}${speakerTurnIds.length === 1
      ? 'unique_overlapping_turn_segment' : 'contiguous_unique_overlapping_turn_segments'}`,
    turn_received_start_time_ms: turn.start, turn_received_end_time_ms: turn.end,
    association_tolerance_ms: { before: 0, after: 0 },
  } }
}

export function approachRequestId(sessionId, callId) {
  return `approach-${createHash('sha256').update(JSON.stringify([sessionId, callId])).digest('hex')}`
}
