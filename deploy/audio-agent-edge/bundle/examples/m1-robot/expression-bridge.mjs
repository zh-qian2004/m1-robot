import { randomUUID } from 'node:crypto'

export const M1_EMOTIONS = Object.freeze(['neutral', 'warm', 'happy', 'excited', 'confused', 'caring'])

// Display work runs on the next event-loop turn. Audio forwarding and client
// tool receipts never await HTTP, ROS discovery, or completion of an animation.
export class ExpressionBridge {
  constructor({ dashboard, now = Date.now, heartbeatMs = 2_000, onStatus = () => {} } = {}) {
    Object.assign(this, { dashboard, now, heartbeatMs, onStatus })
    this.sessionId = randomUUID()
    this.sequence = 0
    this.userText = ""
    this.replyText = new Map()
    this.analysis = null
    this.analyzed = new Set()
    this.turnId = null
    this.voiceState = 'idle'
    this.sleeping = false
    this.audioPreparing = false
    this.audioPreparingHoldUntil = 0
    this.audioPreparingTimer = null
    this.playbackId = null
    this.retiredResponses = new Set()
    this.currentResponses = new Set()
    this.activeTools = new Set()
    this.emotion = 'neutral'
    this.intensity = 0
    this.emotionUntil = 0
    this.stopped = false
    this.pending = false
    this.inFlight = false
    this.scheduled = null
    this.retryAt = 0
  }

  start() {
    this.timer = setInterval(() => this.#schedule(), this.heartbeatMs)
    this.timer.unref?.()
    this.#schedule()
  }

  stop() {
    clearInterval(this.timer)
    clearImmediate(this.scheduled)
    this.#resetAudioPreparing()
    this.stopped = true
    this.pending = false
    // The server-side lease expires even if shutdown cannot reach Dashboard.
  }

  #retire(id) {
    if (!id) return
    this.retiredResponses.add(id)
    if (this.retiredResponses.size > 64) this.retiredResponses.delete(this.retiredResponses.values().next().value)
  }

  observeGateway(event) {
    if (!event || this.stopped) return
    const type = event.type
    if (type === 'voice.sleep') {
      if (event.state === 'sleeping') this.setSleeping(true)
      else if (event.state === 'awake') this.setSleeping(false)
      return
    }
    // Late tool/playback/transcript events must not replace standby display.
    if (this.sleeping) return
    if (type === 'transcript.delta' || type === 'transcript.final') {
      if (event.turnId && this.turnId && event.turnId !== this.turnId) return
      if (event.role === 'user') {
        if (type === 'transcript.final') this.userText = String(event.content || '').slice(0, 600)
        return
      }
      if (event.role !== 'assistant' || !event.responseId || this.retiredResponses.has(event.responseId)) return
      const id = event.responseId
      const previous = this.replyText.get(id) || ''
      const text = type === 'transcript.final' ? String(event.content || '') : previous + String(event.content || '')
      this.replyText.set(id, text.slice(0, 600))
      if (this.analyzed.has(id)) return
      const sentence = text.match(/^([\s\S]{6,}?[.。！？!?；;])/u)?.[1]
      if (!sentence && type !== 'transcript.final') return
      const content = (sentence || text).trim().slice(0, 240)
      if (!content) return
      this.analyzed.add(id)
      this.analysis = { response_id: id, user_text: this.userText, assistant_text: content }
      if (!this.playbackId) this.voiceState = 'idle'
      this.#schedule()
      return
    }
    if (type === 'turn.started') {
      this.userText = ''
      this.replyText.clear()
      this.analyzed.clear()
      this.analysis = null
      for (const id of this.currentResponses) this.#retire(id)
      this.currentResponses.clear()
      this.#retire(this.playbackId)
      this.playbackId = null
      this.turnId = event.turnId
      this.voiceState = 'listening'
      this.activeTools.clear()
      this.#clearEmotion()
    } else if (type === 'voice.state') {
      if (event.turnId && this.turnId && event.turnId !== this.turnId) return
      // Only voice.sleep owns the sleep transition. A voice phase must never
      // make the display show the sleeping animation by itself.
      if (['idle', 'listening', 'processing', 'speaking'].includes(event.state)) {
        this.voiceState = event.state
      }
    } else if (type === 'response.started') {
      if (event.turnId && this.turnId && event.turnId !== this.turnId) return
      if (event.responseId) this.currentResponses.add(event.responseId)
      if (!this.playbackId) this.voiceState = 'processing'
    } else if (type === 'response.interrupted' || type === 'playback.clear') {
      if (event.responseId && this.playbackId && event.responseId !== this.playbackId) {
        this.#retire(event.responseId)
        return
      }
      this.#retire(event.responseId || this.playbackId)
      if (!event.responseId) {
        for (const id of this.currentResponses) this.#retire(id)
        this.currentResponses.clear()
      }
      this.playbackId = null
      this.voiceState = 'listening'
      this.activeTools.clear()
      this.#clearEmotion()
    } else if (type === 'tool.call') {
      if (event.turnId && this.turnId && event.turnId !== this.turnId) return
      if (event.name === 'm1_set_emotion' || event.name?.endsWith('.m1_set_emotion')) return
      if (event.surface !== 'frontend') return
      if (event.status === 'received' || event.status === 'running') this.activeTools.add(event.callId)
      else {
        this.activeTools.delete(event.callId)
        if (!this.activeTools.size && !this.playbackId) this.voiceState = 'idle'
      }
    } else return
    this.#schedule()
  }

  setPlayback(active, record = {}) {
    if (this.sleeping) return
    const id = record.responseId
    if (!id || this.retiredResponses.has(id)) return
    if (active) {
      this.playbackId = id
    } else if (this.playbackId === id) {
      this.playbackId = null
      this.#retire(id)
      // Audio generation may finish before the physical speaker has drained.
      // The playback receipt, rather than audio.done, ends the speaking state.
      if (this.voiceState !== 'listening') this.voiceState = 'idle'
    } else return
    this.#schedule()
  }

  setAudioPreparing(value, { minimumMs = 0, immediate = false } = {}) {
    const preparing = value === true
    const wasVisible = this.audioPreparing || this.now() < this.audioPreparingHoldUntil
    clearTimeout(this.audioPreparingTimer)
    this.audioPreparingTimer = null
    if (preparing && minimumMs > 0) {
      this.audioPreparingHoldUntil = Math.max(this.audioPreparingHoldUntil, this.now() + minimumMs)
    }
    this.audioPreparing = preparing
    if (!preparing) {
      if (immediate || this.now() >= this.audioPreparingHoldUntil) {
        this.audioPreparingHoldUntil = 0
      } else {
        this.audioPreparingTimer = setTimeout(() => {
          this.audioPreparingTimer = null
          this.audioPreparingHoldUntil = 0
          this.#schedule()
        }, this.audioPreparingHoldUntil - this.now())
        this.audioPreparingTimer.unref?.()
      }
    }
    if (wasVisible !== (this.audioPreparing || this.now() < this.audioPreparingHoldUntil)) this.#schedule()
  }

  observeComponentStatus(status = {}) {
    if (status.component !== 'audio_output') return
    if (status.state === 'preconnecting' && status.reason !== 'next_response') {
      this.setAudioPreparing(true, { minimumMs: 1_000 })
    } else if (['connecting', 'starting'].includes(status.state)) {
      this.setAudioPreparing(true)
    } else if (['preconnected', 'ready'].includes(status.state)) {
      this.setAudioPreparing(false)
    } else if (['playing', 'idle', 'ended', 'cancelled', 'error', 'preconnect_error'].includes(status.state)) {
      this.setAudioPreparing(false, { immediate: true })
    }
  }

  #resetAudioPreparing() {
    clearTimeout(this.audioPreparingTimer)
    this.audioPreparingTimer = null
    this.audioPreparingHoldUntil = 0
    this.audioPreparing = false
  }

  disconnected() {
    this.sleeping = false
    this.#resetAudioPreparing()
    for (const id of this.currentResponses) this.#retire(id)
    this.currentResponses.clear()
    this.#retire(this.playbackId)
    this.playbackId = null
    this.activeTools.clear()
    this.#clearEmotion()
    this.voiceState = 'offline'
    this.#schedule()
  }

  ready() {
    this.voiceState = 'idle'
    this.#schedule()
  }

  setSleeping(value) {
    const sleeping = value === true
    if (this.sleeping === sleeping) return
    this.sleeping = sleeping
    if (sleeping) this.#resetAudioPreparing()
    for (const id of this.currentResponses) this.#retire(id)
    this.currentResponses.clear()
    this.#retire(this.playbackId)
    this.playbackId = null
    this.activeTools.clear()
    this.replyText.clear()
    this.analyzed.clear()
    this.userText = ''
    this.#clearEmotion()
    this.voiceState = 'idle'
    this.#schedule()
  }

  setEmotion({ emotion, intensity = 0.6, duration_ms = 6_000 } = {}) {
    if (!M1_EMOTIONS.includes(emotion)
      || typeof intensity !== 'number' || !Number.isFinite(intensity) || intensity < 0 || intensity > 1
      || !Number.isInteger(duration_ms) || duration_ms < 500 || duration_ms > 15_000) {
      const error = new Error('emotion must be a supported label, intensity 0–1, duration_ms 500–15000')
      error.code = 'invalid_emotion'
      throw error
    }
    this.emotion = emotion
    this.intensity = intensity
    this.emotionUntil = emotion === 'neutral' ? 0 : this.now() + duration_ms
    this.#schedule()
    return { accepted: true, queued: true, emotion, completion_confirmed: false }
  }

  #clearEmotion() {
    this.emotion = 'neutral'
    this.intensity = 0
    this.emotionUntil = 0
    this.analysis = null
  }

  snapshot() {
    const remaining = Math.max(0, this.emotionUntil - this.now())
    const state = this.sleeping ? 'sleeping' : this.playbackId ? 'speaking'
      : this.audioPreparing ? 'thinking'
        : this.voiceState === 'listening' ? 'listening'
          : this.now() < this.audioPreparingHoldUntil || this.activeTools.size
          || ['processing', 'speaking'].includes(this.voiceState) ? 'thinking'
          : this.voiceState === 'offline' ? 'offline' : 'idle'
    return {
      session_id: this.sessionId, sequence: ++this.sequence, turn_id: this.turnId,
      ...(this.analysis ? { analysis: this.analysis } : {}),
      state, emotion: remaining ? this.emotion : 'neutral',
      intensity: remaining ? this.intensity : 0,
      emotion_remaining_ms: remaining, lease_ms: 6_000,
    }
  }

  #schedule() {
    if (this.stopped) return
    this.pending = true
    if (this.inFlight || this.scheduled || this.now() < this.retryAt) return
    this.scheduled = setImmediate(() => {
      this.scheduled = null
      void this.#flush()
    })
    this.scheduled.unref?.()
  }

  async #flush() {
    if (this.stopped || !this.pending || this.inFlight) return
    this.pending = false
    this.inFlight = true
    try {
      const analysis = this.analysis
      const result = await this.dashboard.expression(this.snapshot())
      if (result?.accepted === false) throw new Error(result.reason || 'Expression rejected')
      if (this.analysis === analysis) this.analysis = null
      this.retryAt = 0
    } catch (error) {
      this.retryAt = this.now() + 2_000
      this.onStatus({ component: 'expression', state: 'unavailable', error })
    } finally {
      this.inFlight = false
      if (this.pending) this.#schedule()
    }
  }
}
