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
      || event.name !== 'm1_approach_caller'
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

export function approachRequestId(sessionId, callId) {
  return `approach-${createHash('sha256').update(JSON.stringify([sessionId, callId])).digest('hex')}`
}
