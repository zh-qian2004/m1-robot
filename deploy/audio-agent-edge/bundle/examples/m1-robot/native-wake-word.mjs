import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

async function ensureWakeWordModel(root) {
  const model = await import('../../shared/wake-word/model-manager.mjs')
  return model.ensureWakeWordModel(root)
}

export class NativeWakeWordRuntime {
  constructor({ python, modelRoot, asrModelRoot = '', keywords, threshold = 0.25, onReady, onDetected, onError,
    batchMs = 100, maxPendingAudioMs = 1000,
    ensureModel = ensureWakeWordModel, spawnProcess = spawn,
    now = Date.now, startupTimeoutMs = 45_000, stallTimeoutMs = 5_000,
    retryMinMs = 500, retryMaxMs = 15_000 }) {
    Object.assign(this, { python, modelRoot, asrModelRoot, keywords, threshold, onReady, onDetected, onError })
    this.ready = false
    this.enabled = false
    this.pending = 0
    this.generation = 0
    this.resetPending = false
    this.batchMs = batchMs
    this.ensureModel = ensureModel
    this.spawnProcess = spawnProcess
    Object.assign(this, { now, startupTimeoutMs, stallTimeoutMs, retryMinMs, retryMaxMs })
    this.retryAttempts = 0
    this.retryTimer = null
    this.watchdog = null
    this.lastProgressAt = 0
    this.childStartedAt = 0
    this.maxPendingAudioMs = asrModelRoot ? Math.max(2000, maxPendingAudioMs) : maxPendingAudioMs
    this.buffered = []
    this.bufferedBytes = 0
    this.pendingAudioMs = 0
    this.handlesBackpressure = true
    this.startedAt = 0
    this.metrics = { frames: 0, rejected: 0, rejectedAudioMs: 0, processingMs: 0, maxPending: 0,
      maxProcessingMs: 0, acceptedAudioMs: 0, audioMs: 0, maxPendingAudioMs: 0, batchMs,
      resets: 0, restarts: 0, detections: 0, kwsDetections: 0, asrDetections: 0,
      fallbackReady: false, fallbackCalls: 0, fallbackProcessingMs: 0, fallbackError: null, lastError: null,
      rejectedReasons: {}, lastRejectReason: null }
  }

  setEnabled(enabled) {
    if (!enabled) { this.stop(); return }
    if (this.enabled) return
    this.enabled = true
    this.watchdog = setInterval(() => {
      if (!this.child) return
      const expired = !this.ready ? this.now() - this.childStartedAt > this.startupTimeoutMs
        : (this.pending > 0 || this.resetPending) && this.now() - this.lastProgressAt > this.stallTimeoutMs
      if (expired) this.fail(new Error(this.ready ? 'Native wake worker stalled' : 'Native wake worker startup timed out'))
    }, 1000)
    this.watchdog.unref?.()
    this.launch()
  }

  launch() {
    if (!this.enabled) return
    const token = this.token = {}
    this.ensureModel(this.modelRoot).then(directory => {
      if (this.token !== token || !this.enabled) return
      const child = this.spawnProcess(this.python, ['-u', fileURLToPath(new URL('./native-wake-word.py', import.meta.url)),
        directory, Buffer.from(this.keywords).toString('base64'), String(this.threshold)],
      { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true,
        env: { ...process.env, OMP_NUM_THREADS: '1', OPENBLAS_NUM_THREADS: '1',
          M1_WAKE_ASR_MODEL_DIR: this.asrModelRoot } })
      this.child = child
      this.childStartedAt = this.lastProgressAt = this.now()
      let buffer = '', stderr = ''
      child.stderr.on('data', data => { stderr = (stderr + data).slice(-1000) })
      child.stdout.on('data', data => {
        if (this.child !== child) return
        buffer += data
        let newline
        while ((newline = buffer.indexOf('\n')) !== -1) {
          const line = buffer.slice(0, newline); buffer = buffer.slice(newline + 1)
          let event
          try { event = JSON.parse(line) } catch { continue }
          if (event.type === 'ready') {
            this.ready = true; this.startedAt = this.lastProgressAt = this.now()
            this.retryAttempts = 0; this.onReady?.()
          }
          else if (event.type === 'processed') {
            this.lastProgressAt = this.now()
            this.pending = Math.max(0, this.pending - 1)
            this.pendingAudioMs = Math.max(0, this.pendingAudioMs - Number(event.audio_ms || this.batchMs))
            this.metrics.frames++
            this.metrics.processingMs += event.processing_ms || 0
            this.metrics.maxProcessingMs = Math.max(this.metrics.maxProcessingMs, event.processing_ms || 0)
            this.metrics.audioMs += Number(event.audio_ms || this.batchMs)
          } else if (event.type === 'reset.done' && event.generation === this.generation) {
            this.resetPending = false
            this.pending = 0
            this.pendingAudioMs = 0
            this.lastProgressAt = this.now()
          }
          else if (event.type === 'detected' && event.generation === this.generation) {
            this.metrics.detections++
            this.metrics[event.source === 'local_asr' ? 'asrDetections' : 'kwsDetections']++
            this.onDetected?.(event)
          }
          else if (event.type === 'fallback_status') {
            this.metrics.fallbackReady = event.ready === true
            this.metrics.fallbackError = event.error || null
          }
          else if (event.type === 'fallback_result') {
            this.metrics.fallbackCalls++
            this.metrics.fallbackProcessingMs += Number(event.processing_ms || 0)
          }
          else if (event.type === 'error') this.fail(new Error(event.message))
        }
      })
      child.on('error', error => { if (this.child === child) this.fail(error) })
      child.stdin.on('error', error => { if (this.child === child) this.fail(error) })
      child.on('exit', code => {
        if (this.child === child) this.fail(new Error(`Native wake worker exited (${code}): ${stderr}`))
      })
    }).catch(error => { if (this.token === token) this.fail(error) })
  }

  fail(error) {
    if (!this.enabled || this.retryTimer) return
    this.disposeChild()
    this.metrics.lastError = error.message
    this.metrics.restarts++
    const delay = Math.min(this.retryMaxMs, this.retryMinMs * 2 ** Math.min(this.retryAttempts++, 10))
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null
      this.launch()
    }, delay)
    this.retryTimer.unref?.()
    this.onError?.(error)
  }
  accept(audio, sampleRate = 16000) {
    const pcm = Buffer.from(audio, 'base64')
    const durationMs = pcm.length * 1000 / (sampleRate * 2)
    const reason = !this.enabled ? 'disabled' : !this.ready ? 'not_ready' : this.resetPending ? 'reset_pending'
      : this.pendingAudioMs + this.bufferedBytes / 32 + durationMs > this.maxPendingAudioMs
        || this.child.stdin.writableLength > 262144 ? 'backpressure' : null
    if (reason) {
      this.metrics.rejected++
      this.metrics.rejectedAudioMs += durationMs
      this.metrics.lastRejectReason = reason
      this.metrics.rejectedReasons[reason] = (this.metrics.rejectedReasons[reason] || 0) + 1
      if (reason === 'backpressure') this.reset()
      return false
    }
    this.metrics.acceptedAudioMs += durationMs
    this.buffered.push(pcm)
    this.bufferedBytes += pcm.length
    const batchBytes = this.batchMs * sampleRate * 2 / 1000
    if (this.bufferedBytes < batchBytes) return true
    const batch = Buffer.concat(this.buffered, this.bufferedBytes)
    this.buffered = []; this.bufferedBytes = 0
    if (this.pending === 0) this.lastProgressAt = this.now()
    this.pending++
    this.pendingAudioMs += batch.length * 1000 / (sampleRate * 2)
    this.metrics.maxPending = Math.max(this.metrics.maxPending, this.pending)
    this.metrics.maxPendingAudioMs = Math.max(this.metrics.maxPendingAudioMs, this.pendingAudioMs)
    this.child.stdin.write(JSON.stringify({ type: 'audio', audio: batch.toString('base64'), sampleRate }) + '\n')
    return true
  }

  reset() {
    this.buffered = []; this.bufferedBytes = 0
    if (!this.child || this.resetPending) return
    this.resetPending = true
    this.lastProgressAt = this.now()
    this.metrics.resets++
    this.child.stdin.write(JSON.stringify({ type: 'reset', generation: ++this.generation }) + '\n')
  }

  snapshot() {
    return { ...this.metrics, rejectedReasons: { ...this.metrics.rejectedReasons },
      averageProcessingMs: this.metrics.frames ? this.metrics.processingMs / this.metrics.frames : 0,
      processingRealTimeFactor: this.metrics.audioMs ? this.metrics.processingMs / this.metrics.audioMs : 0,
      pendingAudioMs: this.pendingAudioMs, bufferedAudioMs: this.bufferedBytes / 32,
      elapsedMs: this.startedAt ? this.now() - this.startedAt : 0,
      recovering: Boolean(this.retryTimer) || (this.enabled && !this.ready),
      resetPending: this.resetPending, ready: this.ready }
  }

  stop() {
    this.enabled = false
    clearTimeout(this.retryTimer); this.retryTimer = null
    clearInterval(this.watchdog); this.watchdog = null
    this.disposeChild()
  }

  disposeChild() {
    this.ready = false; this.token = null
    this.metrics.fallbackReady = false
    const child = this.child; this.child = null
    child?.kill()
    if (child) {
      const timer = setTimeout(() => { if (child.exitCode === null) child.kill('SIGKILL') }, 2000)
      timer.unref()
      child.once('exit', () => clearTimeout(timer))
    }
    this.pending = 0; this.pendingAudioMs = 0; this.buffered = []; this.bufferedBytes = 0
    this.resetPending = false; this.generation = 0
  }
}
