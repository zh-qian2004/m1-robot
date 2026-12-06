import { WakeWordRuntime } from '../../shared/wake-word/runtime.mjs'
import { NativeWakeWordRuntime } from './native-wake-word.mjs'

// English letter M + Chinese 一, or English M one. Tokens are checked against
// the downloaded model before inference; both pronunciations have one label.
export const M1_WAKE_KEYWORDS = [
  'n ǐ h ǎo EH1 M y ī @你好M1',
  'n ǐ h ǎo EH1 M IY1 @你好M1',
  'n ǐ h ǎo EH1 M W AH1 N @你好M1',
  'n ǐ h ǎo ài m ǔ y ī @你好M1',
  'n ǐ h ǎo ài m ǔ IY1 @你好M1',
].join('\n') + '\n'

export class M1WakeWord {
  constructor({ enabled = true, modelRoot, asrModelRoot = '', threshold = 0.25, idleMs = 60_000,
    sendGateway, onStatus = () => {}, onTelemetry = () => {},
    now = Date.now, python = '', onSleep = () => {}, onWake = () => {}, RuntimeClass = python ? NativeWakeWordRuntime : WakeWordRuntime } = {}) {
    Object.assign(this, { enabled, idleMs, sendGateway, onStatus, onTelemetry, now, onSleep, onWake })
    this.sleeping = enabled
    this.connected = false
    this.voiceReady = false
    this.suspended = false
    this.muted = false
    this.playing = false
    this.voiceBusy = false
    this.failed = false
    this.lastActivity = now()
    this.ring = []
    this.ringBytes = 0
    this.lastTelemetryAt = now()
    this.forward = null
    this.preRollBytes = asrModelRoot ? 192_000 : 96_000
    this.runtime = new RuntimeClass({ python, modelRoot, asrModelRoot, keywords: M1_WAKE_KEYWORDS, threshold,
      onReady: () => {
        this.failed = false
        this.onTelemetry({ event: 'wake_word.ready' })
        this.report()
      },
      onDetected: event => this.wake(event?.source || 'kws', event?.lookback_ms),
      onError: error => {
        this.failed = true
        this.clearRing()
        this.report(error)
      },
    })
  }

  start() {
    if (!this.enabled) { this.report(); return }
    this.runtime.setEnabled(true)
    this.timer = setInterval(() => {
      if (this.now() - this.lastTelemetryAt >= 5000 && this.runtime.snapshot) {
        this.lastTelemetryAt = this.now()
        this.onTelemetry({ event: 'wake_word.detector', sleeping: this.sleeping, ...this.runtime.snapshot() })
      }
      if (this.connected && !this.sleeping && !this.playing && !this.voiceBusy
        && !this.suspended && this.idleMs > 0 && this.now() - this.lastActivity >= this.idleMs) {
        this.sleep('idle')
      }
    }, 500)
    this.timer.unref?.()
    this.report()
  }

  stop() { clearInterval(this.timer); this.runtime.stop(); this.clearRing() }
  clearRing() { clearTimeout(this.drainTimer); this.drainTimer = null; this.ring = []; this.ringBytes = 0 }

  report(error) {
    const state = !this.enabled ? 'disabled' : this.failed ? 'error'
      : this.muted ? 'muted' : this.suspended ? 'suspended'
        : !this.runtime.ready ? 'loading' : !this.connected ? 'disconnected'
          : this.sleeping ? 'waiting' : !this.voiceReady ? 'waking' : 'awake'
    this.onStatus({ component: 'wake_word', state, keyword: '你好M1', ...(error ? { error } : {}) })
  }

  connection(state) {
    if (!this.enabled) return
    this.connected = state === 'ready'
    if (!this.connected) {
      this.sleeping = true
      this.voiceReady = false
      this.voiceBusy = false
      this.clearRing()
      this.runtime.reset()
    } else {
      this.suspended = false
      this.sleep('connected')
    }
    this.report()
  }

  sleep(reason = 'requested') {
    if (!this.enabled) return false
    this.sleeping = true
    this.clearRing()
    this.runtime.reset()
    this.onSleep(reason)
    if (this.connected) {
      this.sendGateway({ type: 'client.presence.update', state: 'sleeping' })
      this.sendGateway({ type: 'input.mute' })
    }
    this.onTelemetry({ event: 'wake_word.sleep', reason })
    this.report()
    return true
  }

  wake(source = 'kws', lookbackMs) {
    if (!this.enabled || !this.sleeping || !this.connected || this.suspended || this.muted || this.failed) return false
    const detectedAt = this.now()
    // Both events must use the synchronous voice-event lane. presence.update
    // is queued separately, so input.unmute can overtake it and skip ensure().
    if (!this.sendGateway({ type: 'wake' })
      || !this.sendGateway({ type: 'input.unmute' })) return false
    // Extra ASR retention is a safety margin, not six seconds to replay on
    // every fast KWS wake. Retain only the actual phrase plus inference lag.
    const desiredMs = Number.isFinite(lookbackMs) ? lookbackMs : 3000 + (this.runtime.pendingAudioMs || 0)
    const keepBytes = Math.ceil(Math.max(1000, Math.min(6000, desiredMs))) * 32
    while (this.ringBytes > keepBytes && this.ring.length) {
      const first = this.ring[0], excess = this.ringBytes - keepBytes
      if (first.length <= excess) { this.ring.shift(); this.ringBytes -= first.length }
      else { this.ring[0] = first.subarray(excess); this.ringBytes -= excess }
    }
    this.sleeping = false
    this.onWake()
    this.lastActivity = detectedAt
    this.runtime.reset()
    this.onTelemetry({ event: 'wake_word.detected', keyword: '你好M1', source, detected_at_ms: detectedAt })
    this.report()
    this.flush()
    return true
  }

  flush() {
    if (this.sleeping || !this.voiceReady || !this.connected || this.suspended || this.muted) return
    if (this.drainTimer || !this.ringBytes) return
    // Replay at at most 2x real time, in <=100ms packets. A synchronous burst
    // of several seconds overloads the provider VAD and hides capture timing.
    let remaining = 3200
    const chunks = []
    while (remaining > 0 && this.ring.length) {
      const frame = this.ring[0]
      const count = Math.min(remaining, frame.length)
      chunks.push(frame.subarray(0, count))
      this.ringBytes -= count
      remaining -= count
      if (count === frame.length) this.ring.shift()
      else this.ring[0] = frame.subarray(count)
    }
    this.forward?.(Buffer.concat(chunks))
    if (this.ringBytes) {
      this.drainTimer = setTimeout(() => { this.drainTimer = null; this.flush() }, 50)
      this.drainTimer.unref?.()
    }
  }

  accept(pcm, forward) {
    this.forward = forward
    if (!this.enabled) { forward(pcm); return }
    if (!this.connected || this.suspended || this.muted || this.failed) return
    if (!this.sleeping && this.voiceReady && !this.ringBytes && !this.drainTimer) { forward(pcm); return }
    // Keep the complete wake phrase while asleep; preserve up to 8s during cold start
    // so a command immediately after the keyword does not lose its beginning.
    const maxBytes = this.sleeping ? this.preRollBytes : 384_000
    this.ring.push(pcm)
    this.ringBytes += pcm.length
    while (this.ringBytes > maxBytes && this.ring.length) {
      const first = this.ring[0]
      const excess = this.ringBytes - maxBytes
      if (first.length <= excess) { this.ring.shift(); this.ringBytes -= first.length }
      else { this.ring[0] = first.subarray(excess); this.ringBytes -= excess }
    }
    if (!this.sleeping && this.voiceReady) { this.flush(); return }
    if (this.sleeping && !this.runtime.accept(pcm.toString('base64'), 16_000)) {
      this.clearRing()
      if (!this.runtime.handlesBackpressure) this.runtime.reset()
    }
  }

  playback(active) {
    this.playing = active
    this.lastActivity = this.now()
  }

  observe(event) {
    if (!this.enabled) return
    if (event.type === 'voice.ready') {
      this.voiceReady = true
      if (!this.sleeping) this.onTelemetry({ event: 'wake_word.frontend_ready', buffered_audio_ms: this.ringBytes / 32 })
      this.flush()
      this.report()
    } else if (event.type === 'voice.connection' && event.state !== 'connected') {
      this.voiceReady = false
    } else if (event.type === 'voice.sleep' && event.state === 'sleeping' && !this.sleeping) {
      this.sleep('gateway')
    } else if (event.type === 'input.suspend') {
      this.suspended = true
      this.clearRing()
      this.runtime.reset()
      this.sendGateway({ type: 'input.suspend.ack', owner: event.owner })
      this.report()
    } else if (event.type === 'input.resume') {
      this.suspended = false
      this.sleep('resume')
    } else if (event.type === 'voice.state') {
      this.voiceBusy = ['listening', 'processing', 'speaking'].includes(event.state)
      this.lastActivity = this.now()
    }
  }

  setMuted(value) {
    this.muted = value === true
    this.clearRing()
    this.runtime.reset()
    this.sleep('mute_changed')
    this.report()
  }

  definitions() {
    return this.enabled ? [{
      name: 'm1_sleep',
      description: '用户说“进入休眠”“先别听了”“语音待机”“休息一下”等明确要求暂停语音交互时，立即调用本工具进入语音待机。无需查询机器人状态或等待后台任务。成功后保持安静，用户说“你好M1”即可重新唤醒。该工具只控制语音交互，保留后台任务与机器人当前运动状态。',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
      response_on_success: 'none', max_calls_per_turn: 1,
    }] : []
  }

  handleAction(event) {
    if (event.name === 'client.tool.m1_sleep') {
      if (!this.enabled || this.failed || !this.runtime.ready) return {
        status: 'failed', error: { code: 'wake_word_unavailable', message: '唤醒检测尚未就绪，语音待机未执行。' },
      }
      if (event.arguments && (typeof event.arguments !== 'object' || Array.isArray(event.arguments)
        || Object.keys(event.arguments).length)) return {
        status: 'failed', error: { code: 'invalid_arguments', message: '语音休眠工具不接受参数。' },
      }
      this.sleep('voice_command')
      return { status: 'completed', output: { state: 'sleeping', wake_word: '你好M1' } }
    }
    if (!this.enabled || event.name !== 'desktop.presence.enter_sleep') return null
    this.sleep('requested')
    return { status: 'completed', output: { state: 'sleeping' } }
  }
}
