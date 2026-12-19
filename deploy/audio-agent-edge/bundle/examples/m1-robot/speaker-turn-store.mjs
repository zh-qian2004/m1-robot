import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import { robotEvidenceRequest, isCountingTranscript, concatenatedCountingSequence } from '../../shared/robot-evidence.mjs'
import { captureTiming, resolveApproachUtterance } from './approach-context.mjs'

// Background-only projection. No text from this store is pushed to the model.
export class SpeakerTurnStore {
  constructor({ path = '', sessionId = 'main', now = Date.now, settleMs = 5000, queryAnchorTtlMs = 120000 } = {}) {
    Object.assign(this, { path, sessionId, now, settleMs, queryAnchorTtlMs })
    this.turns = []
    this.segments = []
    this.ready = false
    this.registrations = []
    this.profileNames = {}
    this.load()
  }

  load() {
    if (!this.path) return
    try {
      const data = JSON.parse(readFileSync(this.path, 'utf8'))
      if (data.sessionId !== this.sessionId) return
      this.turns = data.turns || []
      this.segments = data.segments || []
      this.registrations = data.registrations || []
      this.profileNames = data.profileNames || {}
      this.ready = data.ready === true && this.now() - data.updatedAt < 15000
    } catch { /* A new session starts with no evidence. */ }
  }

  save() {
    if (!this.path) return
    mkdirSync(dirname(this.path), { recursive: true })
    const temporary = `${this.path}.${process.pid}.tmp`
    writeFileSync(temporary, JSON.stringify({
      sessionId: this.sessionId, updatedAt: this.now(), ready: this.ready,
      turns: this.turns.slice(-200), segments: this.segments.slice(-400),
      registrations: this.registrations.slice(-100),
      profileNames: this.profileNames,
    }), { mode: 0o600 })
    renameSync(temporary, this.path)
  }

  observe(event = {}) {
    if (!['turn.started', 'transcript.final', 'transcript.discard'].includes(event.type)) return
    const id = String(event.turnId || event.turn_id || '')
    if (!id) return
    let turn = this.turns.find(item => item.id === id)
    if (event.type === 'turn.started' && !turn) {
      turn = { id, start: this.now(), end: null, text: '', transcript_status: 'pending', discard_reason: null }
      this.turns.push(turn)
      this.turns = this.turns.slice(-200)
    }
    if (!turn) return
    if (event.type === 'transcript.final' && event.role === 'user') {
      turn.text = String(event.content || '').slice(0, 16000)
      turn.end = this.now()
      turn.transcript_status = turn.text ? 'valid' : 'missing'
      turn.discard_reason = null
    } else if (event.type === 'transcript.discard' && event.role === 'user') {
      turn.end = this.now()
      turn.transcript_status = 'invalid'
      turn.discard_reason = String(event.reason || 'transcription_failed')
    }
    this.save()
  }

  speakerEvent(event) {
    let changed = false
    if (event.type === 'speaker.status') {
      this.ready = event.ready === true
      if (Array.isArray(event.profiles)) {
        this.profileNames = Object.fromEntries(event.profiles.filter(p => p.speaker_id && p.display_name)
          .map(p => [String(p.speaker_id), String(p.display_name)]))
      }
      changed = true
    }
    if (event.type === 'speaker.identity_bound' && event.speaker_id && event.display_name) {
      this.profileNames[String(event.speaker_id)] = String(event.display_name)
      changed = true
    }
    if (event.type === 'speaker.auto_registered' && event.speaker_id) {
      const registration = { speaker_id: event.speaker_id, display_name: event.display_name || event.speaker_id,
        occurred_at: Number(event.occurred_at) * 1000 || this.now(),
        evidence: Array.isArray(event.evidence) ? event.evidence.map(String) : [] }
      this.registrations = [...this.registrations.filter(r => r.speaker_id !== registration.speaker_id), registration].slice(-100)
      changed = true
    }
    const id = event.speaker_turn_id
    if (id && ['speaker.turn.started', 'speaker.turn.ended', 'speaker.identity'].includes(event.type)) {
      let segment = this.segments.find(item => item.id === id)
      if (!segment) {
        segment = { id, start: null, end: null, identity: null }
        this.segments.push(segment)
      }
      const at = Number(event.occurred_at) * 1000 || this.now()
      segment.capture = { ...segment.capture, ...captureTiming(event) }
      if (event.type === 'speaker.turn.started') {
        segment.start = at
        segment.startedReceivedAt ??= this.now()
      } else if (event.type === 'speaker.identity') {
        segment.identity = event
        // Sequence span describes the captured segment, excluding inference delay.
        const frames = Number(event.audio_end_sequence) - Number(event.audio_start_sequence)
        segment.end = segment.start !== null && frames >= 0 ? segment.start + frames * 20 : at
      }
      if (event.type !== 'speaker.turn.started') {
        segment.audioComplete = true
        // Identity inference may finish later than ended; keep the first end receipt.
        segment.endedReceivedAt ??= this.now()
      }
      this.segments = this.segments.slice(-400)
      changed = true
    }
    // Directional 512 ms candidates and provisional identities are high-rate,
    // ephemeral events. They do not mutate this projection, so synchronously
    // rewriting the complete turn history for each one only blocks Agent I/O.
    if (changed) this.save()
    return changed
  }

  approachUtterance(turnId, { refresh = false } = {}) {
    if (refresh) this.load()
    return resolveApproachUtterance({ turns: this.turns, segments: this.segments,
      sessionId: this.sessionId, turnId, now: this.now() })
  }

  resolveTurn({ target = 'current', turn_id, query, subject } = {}, kind = 'speaker', questionTurnId) {
    const questionIndex = questionTurnId ? this.turns.findIndex(t => t.id === questionTurnId) : this.turns.length - 1
    const current = this.turns[questionIndex]
    const request = robotEvidenceRequest(current?.text)
    if (kind === 'speaker' && request?.kind === 'identity' && request.args.target === 'current') {
      turn_id = current.id
    }
    if (kind === 'speaker' && request?.kind === 'score') {
      turn_id = undefined
      target = request.args.target
    }
    if (!turn_id && request && ((kind === 'speaker' && request.tool === 'm1_get_speaker') || (kind === 'utterance' && request.tool === 'm1_get_utterance'))) {
      // The live question determines the referent; model-supplied defaults must
      // not turn a follow-up into a query about the new question's speaker.
      if (request.kind === 'score' || request.args.subject === 'counting') {
        target = request.args.target
        subject = request.args.subject
      }
    }
    if (target === 'last_query' && !turn_id) {
      let anchor = this.queryAnchors?.[kind]
      try {
        if (this.path) anchor = JSON.parse(readFileSync(`${this.path}.${kind}-query.json`, 'utf8'))
      } catch { /* no preceding identity query */ }
      if (anchor?.sessionId === this.sessionId && anchor.kind === kind
          && this.now() - anchor.requested_at >= 0 && this.now() - anchor.requested_at <= this.queryAnchorTtlMs) {
        turn_id = anchor.turn_id
        this.queryAnchors ||= {}
        this.queryAnchors[kind] = anchor
      }
      else if (anchor?.sessionId === this.sessionId && anchor.kind === kind) return { status: 'unavailable', reason: 'previous_query_expired', speaker_id: null,
        guidance: '上次身份查询已过期，请用户指明要查询哪句话，不要引用旧身份。' }
      else return { status: 'unavailable', reason: 'no_previous_query', speaker_id: null }
    }
    const previous = this.turns.slice(0, Math.max(0, questionIndex))
    let selected
    if (turn_id) selected = this.turns.find(turn => turn.id === turn_id)
    else if (target === 'previous') selected = previous.at(-1)
    else if (target === 'search') {
      const text = String(query || '').trim()
      // A numeric sequence followed by its question may be transcribed as one
      // utterance. Include that concrete sequence instead of selecting an older one.
      const candidates = subject === 'counting' && concatenatedCountingSequence(current?.text)
        ? [...previous, current] : previous
      const matches = candidates.filter(turn => subject === 'counting'
        ? current.start - turn.start < 120000 && isCountingTranscript(turn.text)
        : text && turn.text.includes(text))
      if (subject === 'counting') {
        // A recent discarded utterance can be the missing counting round.
        // Prefer exposing that gap over silently using yesterday's transcript.
        const recentGap = [...previous].reverse().find(turn => turn.transcript_status === 'invalid'
          && turn.end - turn.start >= 2000 && current.start - turn.start < 120000)
        const lastMatch = matches.at(-1)
        selected = recentGap && (!lastMatch || recentGap.start > lastMatch.start) ? recentGap : lastMatch
      } else if (matches.length !== 1) return {
        status: 'unavailable', reason: matches.length ? 'ambiguous_turn' : 'turn_not_found',
        candidates: matches.slice(-10).map(turn => ({ turn_id: turn.id, transcript: turn.text })),
      }
      else selected = matches[0]
    } else selected = current
    if (!selected) return { status: 'unavailable', reason: 'turn_not_found', speaker_id: null }
    this.queryAnchors ||= {}
    // Following up on an anchor must not extend its lifetime indefinitely.
    const requestedAt = target === 'last_query' ? (this.queryAnchors[kind]?.requested_at ?? this.now()) : this.now()
    this.queryAnchors[kind] = { sessionId: this.sessionId, kind, turn_id: selected.id, requested_at: requestedAt }
    if (this.path) {
      const path = `${this.path}.${kind}-query.json`
      const temporary = `${path}.${process.pid}.tmp`
      mkdirSync(dirname(path), { recursive: true })
      writeFileSync(temporary, JSON.stringify(this.queryAnchors[kind]), { mode: 0o600 })
      renameSync(temporary, path)
    }
    return { selected }
  }

  queryUtterance(args = {}, { refresh = false } = {}) {
    if (refresh) this.load()
    const result = this.resolveTurn(args, 'utterance')
    if (!result.selected) return result
    const turn = result.selected
    const valid = Boolean(turn.text) && turn.transcript_status !== 'invalid'
    return { status: valid ? 'available' : 'unavailable', turn_id: turn.id,
      started_at: turn.start, ended_at: turn.end,
      transcript: valid ? turn.text : null,
      counting: valid ? concatenatedCountingSequence(turn.text) : null,
      transcript_status: turn.transcript_status || (valid ? 'valid' : 'missing'),
      reason: valid ? null : turn.discard_reason || 'transcript_missing',
      guidance: valid ? 'Answer using only this recorded utterance.' : 'This utterance has no reliable transcript. Explain that its content cannot be confirmed; do not infer a number from older conversations.' }
  }

  // Binding is a write: no proximity window or hidden unknown/unfinished audio.
  bindingEvidence(turnId, { refresh = false } = {}) {
    if (refresh) this.load()
    const turn = this.turns.find(item => item.id === turnId)
    const base = { turn_id: turnId, speaker_turn_ids: [] }
    if (!turn) return { ...base, status: 'unavailable', reason: 'turn_not_found' }
    if (turn.end === null || turn.transcript_status === 'pending') {
      return { ...base, status: 'pending', reason: 'transcript_pending' }
    }
    if (turn.transcript_status !== 'valid' || !turn.text) {
      return { ...base, status: 'unavailable', reason: 'transcript_unavailable' }
    }
    if (!Number.isFinite(turn.start) || !Number.isFinite(turn.end) || turn.end <= turn.start) {
      return { ...base, status: 'unavailable', reason: 'invalid_turn_interval' }
    }
    const overlaps = (segment, candidate) => Number.isFinite(segment.start)
      && Number.isFinite(candidate.start)
      && Math.max(segment.start, candidate.start)
        < Math.min(segment.end ?? this.now(), candidate.end ?? this.now())
    const relevant = this.segments.filter(segment => overlaps(segment, turn))
    if (!relevant.length) return { ...base, status: 'pending', reason: 'audio_evidence_pending' }
    if (relevant.length > 16 || relevant.some(s => typeof s.id !== 'string' || !s.id || s.id.length > 120)) {
      return { ...base, status: 'unavailable', reason: 'invalid_audio_evidence' }
    }
    if (relevant.some(segment => this.turns.some(other => other.id !== turn.id && overlaps(segment, other)))) {
      return { ...base, status: 'unavailable', reason: 'ambiguous_turn_overlap' }
    }
    if (relevant.some(segment => !segment.identity || !Number.isFinite(segment.end))) {
      return { ...base, status: 'pending', reason: 'audio_evidence_pending' }
    }
    const identities = relevant.map(segment => segment.identity)
    if (identities.some(item => !Number.isFinite(item.audio_start_sequence)
      || !Number.isFinite(item.audio_end_sequence)
      || item.audio_end_sequence <= item.audio_start_sequence)) {
      return { ...base, status: 'unavailable', reason: 'capture_interval_unavailable' }
    }
    const verified = identities.filter(item => item.status === 'verified' && item.speaker_id)
    if (new Set(verified.map(item => item.speaker_id)).size > 1) {
      return { ...base, status: 'unavailable', reason: 'conflicting_speakers' }
    }
    if (verified.length && verified.length !== identities.length) {
      return { ...base, status: 'unavailable', reason: 'mixed_identity_evidence' }
    }
    if (!verified.length && identities.length !== 1) {
      return { ...base, status: 'unavailable', reason: 'ambiguous_unknown_segments' }
    }
    if (identities.some(item => !['verified', 'unknown'].includes(item.status)
      || (item.status === 'unknown' && item.reason !== 'low_score')
      || item.quality?.playback_frames > 0)) {
      return { ...base, status: 'unavailable', reason: 'unusable_audio_evidence' }
    }
    return { ...base, status: 'available', speaker_turn_ids: relevant.map(s => s.id),
      speaker_id: verified[0]?.speaker_id ?? null }
  }

  query(args = {}, { refresh = false, questionTurnId, referenceTurnId } = {}) {
    if (refresh) this.load()
    const turns = this.turns
    const selection = referenceTurnId ? { selected: this.turns.find(t => t.id === referenceTurnId) }
      : this.resolveTurn(args, 'speaker', questionTurnId)
    if (!selection.selected) return referenceTurnId
      ? { status: 'unavailable', reason: 'turn_not_found', turn_id: referenceTurnId } : selection
    const { selected } = selection

    const base = { turn_id: selected.id, transcript: selected.transcript_status === 'invalid' ? null : selected.text,
      transcript_status: selected.transcript_status || (selected.text ? 'valid' : 'missing'),
      started_at: selected.start, ended_at: selected.end, speaker_id: null, display_name: null,
      confidence: null, threshold: null, score_kind: 'speaker_similarity_not_probability' }
    const matched = this.segments.filter(segment => {
      if (segment.start === null) return false
      // Match the captured interval, never identity completion time. Realtime
      // VAD may report a turn several seconds after capture started, so a long
      // segment remains eligible when its captured END is near the Gateway turn.
      const segmentEnd = segment.end ?? segment.start
      const possible = turns.filter(turn => segmentEnd >= turn.start - 3000
        && segment.start <= (turn.end ?? this.now()) + 250)
        .sort((a, b) => {
          const distance = turn => {
            const turnEnd = turn.end ?? this.now()
            if (segmentEnd < turn.start) return turn.start - segmentEnd
            if (segment.start > turnEnd) return segment.start - turnEnd
            return 0
          }
          return distance(a) - distance(b)
            || Math.abs(a.start - segment.start) - Math.abs(b.start - segment.start)
        })
      return possible[0]?.id === selected.id
    })
    const results = matched.map(segment => segment.identity).filter(Boolean)
    // Keep the score and threshold from the SAME segment, even for unknown.
    const scored = results.filter(item => Number.isFinite(item.confidence))
    const bestScore = scored.reduce((best, item) => !best || item.confidence > best.confidence ? item : best, null)
    if (bestScore) Object.assign(base, { confidence: bestScore.confidence,
      threshold: Number.isFinite(bestScore.threshold) ? bestScore.threshold : null,
      score_evidence: bestScore.speaker_turn_id })
    base.evidence = results.map(item => item.speaker_turn_id).filter(Boolean)
    base.subsequent_registrations = this.registrations.filter(r => r.evidence.some(id => base.evidence.includes(id)))
      .map(r => ({ speaker_id: r.speaker_id, display_name: this.profileNames[r.speaker_id] || r.display_name, registered_at: r.occurred_at }))
    base.guidance = '仅按本结果的原话、时间和轮次回答。相似度不是正确概率。subsequent_registrations 表示后来归档的身份，不改变采样当时的识别分数。'
    const verified = results.filter(item => item.status === 'verified' && item.speaker_id)
    const ids = new Set(verified.map(item => item.speaker_id))
    if (ids.size > 1) return { ...base, status: 'unknown', reason: 'conflicting_speakers' }
    // An open or unsettled turn may still receive new/conflicting segment evidence.
    const waiting = selected.end === null || matched.some(segment => !segment.identity)
    if (waiting && this.now() - (selected.end ?? selected.start) < this.settleMs) {
      return { ...base, status: 'pending', reason: 'processing', retry_after_ms: 500 }
    }
    if (verified.length) {
      const best = verified.reduce((a, b) => a.confidence >= b.confidence ? a : b)
      return { ...base, status: 'verified', speaker_id: best.speaker_id,
        display_name: this.profileNames[best.speaker_id] || best.display_name, role: best.role, confidence: best.confidence, threshold: best.threshold ?? null,
        score_evidence: best.speaker_turn_id,
        evidence: verified.map(item => item.speaker_turn_id) }
    }
    if (results.length) {
      const failure = results.find(item => item.status === 'failed')
      if (failure) return { ...base, status: 'unavailable', reason: 'recognition_failed' }
      const diagnostic = bestScore || results.at(-1)
      const candidates = new Set(results.map(item => item.candidate_id).filter(Boolean))
      const unknown = { ...base, status: 'unknown', reason: diagnostic.reason || diagnostic.status }
      if (candidates.size === 1 && !base.subsequent_registrations.length) {
        unknown.candidate_id = [...candidates][0]
        unknown.candidate_note = '临时声纹编号仅供比较不同轮次，不能确认姓名或用于锁定说话人。'
      }
      return unknown
    }
    if (this.ready && this.now() - (selected.end ?? selected.start) < this.settleMs) {
      return { ...base, status: 'pending', reason: 'processing', retry_after_ms: 500 }
    }
    return { ...base, status: 'unavailable', reason: this.ready ? 'no_correlated_audio' : 'speaker_service_unavailable' }
  }
}
