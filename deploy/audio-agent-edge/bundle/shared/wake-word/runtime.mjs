import { Worker } from 'node:worker_threads'

export class WakeWordRuntime {
  constructor({ modelRoot, keywords, threshold, onReady, onDetected, onError, WorkerClass = Worker }) {
    this.modelRoot = modelRoot
    this.onDetected = onDetected
    this.onError = onError
    Object.assign(this, { keywords, threshold, onReady })
    this.pending = 0
    this.generation = 0
    this.resetPending = false
    this.WorkerClass = WorkerClass
    this.worker = null
    this.enabled = false
    this.ready = false
  }

  setEnabled(enabled) {
    this.enabled = enabled === true
    if (this.enabled) this.#start()
    else this.stop()
  }

  accept(audio, sampleRate = 16_000) {
    if (!this.enabled || !this.ready || !this.worker || !audio || this.pending >= 20) return false
    this.pending += 1
    this.worker.postMessage({ type: 'audio', audio, sampleRate })
    return true
  }

  #start() {
    if (this.worker) return
    const worker = new this.WorkerClass(
      new URL('./worker.mjs', import.meta.url),
      { workerData: { modelRoot: this.modelRoot, keywords: this.keywords, threshold: this.threshold } },
    )
    this.worker = worker
    worker.on('message', message => {
      if (worker !== this.worker) return
      if (message?.type === 'ready') { this.ready = true; this.onReady?.() }
      if (message?.type === 'processed') this.pending = Math.max(0, this.pending - 1)
      if (message?.type === 'reset.done') this.resetPending = false
      if (message?.type === 'detected' && (message.generation ?? 0) === this.generation) this.onDetected?.()
      if (message?.type === 'error') {
        this.onError?.(new Error(message.message))
        this.stop()
      }
    })
    worker.on('error', error => {
      if (worker !== this.worker) return
      this.onError?.(error)
      this.stop()
    })
    worker.on('exit', () => {
      if (worker !== this.worker) return
      this.worker = null
      this.ready = false
      this.onError?.(new Error('Wake-word worker exited unexpectedly'))
    })
  }

  stop() {
    const worker = this.worker
    this.worker = null
    this.ready = false
    this.pending = 0
    this.resetPending = false
    this.generation = 0
    worker?.terminate()
  }

  reset() {
    if (!this.worker || this.resetPending) return
    this.resetPending = true
    this.generation += 1
    this.worker.postMessage({ type: 'reset', generation: this.generation })
  }
}

export { WakeWordRuntime as DesktopWakeWordRuntime }
