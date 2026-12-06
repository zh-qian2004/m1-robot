import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { resolveRuntimePaths } from '../../shared/runtime-paths.mjs'
import { renderTextImage } from './text-renderer.mjs'

function displayError(code, message) {
  const error = new Error(message)
  error.code = code
  return error
}

export class M1TextDisplay {
  constructor({
    directory = join(resolveRuntimePaths().dataDirectory, 'generated-images'),
    renderText = renderTextImage,
    submit = null,
    spawnProcess = spawn,
  } = {}) {
    this.directory = directory
    this.renderText = renderText
    this.submit = submit
    this.spawnProcess = spawnProcess
    this.worker = null
    this.workerReady = false
    this.starting = null
    this.startResolve = null
    this.startReject = null
    this.startTimer = null
    this.stdout = ''
    this.errors = ''
    this.active = null
    this.rendering = false
  }

  start() {
    if (this.submit || this.workerReady) return Promise.resolve()
    if (this.starting) return this.starting
    this.starting = new Promise((resolve, reject) => {
      this.startResolve = resolve
      this.startReject = reject
      const script = join(dirname(fileURLToPath(import.meta.url)), 'display-text-worker.py')
      const child = this.worker = this.spawnProcess('/bin/sh', [
        '-c',
        '. /middleware/humble/setup.sh >/dev/null 2>&1; export ROS_LOG_DIR=/userdata/vision_service/logs; export LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty:$LD_LIBRARY_PATH; renderer_py=/userdata/vision_service/.venv/bin/python; test -x "$renderer_py" || renderer_py=/userdata/developer/dashboard/.venv/bin/python; exec "$renderer_py" "$1"',
        'display-text-worker', script,
      ], { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true })
      this.startTimer = setTimeout(() => {
        child.kill('SIGTERM')
        this.#failStart(displayError('screen_worker_timeout', `屏幕显示服务启动超时：${this.errors}`))
      }, 45_000)
      child.stderr.on('data', data => { this.errors = (this.errors + data).slice(-2_000) })
      child.stdout.on('data', data => this.#consume(data))
      child.on('error', error => this.#failStart(error))
      child.on('close', code => this.#workerClosed(code))
    })
    return this.starting
  }

  async show(args = {}) {
    if (this.rendering || this.active) {
      throw displayError('screen_in_use', '头部屏幕正在显示上一项内容，请稍后再试。')
    }
    const seconds = args.duration_seconds ?? 30
    if (!Number.isInteger(seconds) || seconds < 5 || seconds > 120) {
      throw displayError('invalid_display_duration', '显示时长须为 5–120 秒的整数。')
    }
    this.rendering = true
    try {
      await this.start()
      const rendered = await this.renderText(args.text, {
        directory: this.directory,
        fontSize: args.font_size ?? 30,
        textColor: args.text_color,
        backgroundColor: args.background_color,
      })
      const display = this.submit
        ? await this.submit(rendered.file_path, seconds)
        : await this.#submit(rendered.file_path, seconds)
      return {
        accepted: display?.state === 'submitted',
        display_state: display?.state || 'unknown',
        duration_seconds: seconds,
        completion_confirmed: false,
        truncated: rendered.truncated === true,
      }
    } finally {
      this.rendering = false
    }
  }

  close() {
    this.worker?.kill('SIGTERM')
  }

  #submit(file, seconds) {
    const id = randomUUID()
    return new Promise((resolve, reject) => {
      this.active = { id, resolve, reject, submitted: false }
      this.worker.stdin.write(`${JSON.stringify({ id, file, seconds })}\n`, error => {
        if (!error) return
        if (this.active?.id === id) this.active = null
        reject(error)
      })
    })
  }

  #consume(data) {
    this.stdout += data
    let index
    while ((index = this.stdout.indexOf('\n')) >= 0) {
      const line = this.stdout.slice(0, index).trim()
      this.stdout = this.stdout.slice(index + 1)
      if (line === 'DISPLAY_WORKER_READY') {
        this.workerReady = true
        clearTimeout(this.startTimer)
        this.startResolve?.()
        this.startResolve = null
        this.startReject = null
        this.starting = null
        continue
      }
      if (!line.startsWith('DISPLAY_EVENT ')) continue
      let event
      try { event = JSON.parse(line.slice('DISPLAY_EVENT '.length)) } catch { continue }
      if (!this.active || event.id !== this.active.id) continue
      if (event.event === 'submitted') {
        this.active.submitted = true
        this.active.resolve({ state: 'submitted' })
      } else if (event.event === 'restored') {
        this.active = null
      } else if (event.event === 'error') {
        if (!this.active.submitted) {
          this.active.reject(displayError('screen_display_failed', event.message || '屏幕显示失败。'))
        }
        this.active = null
      }
    }
  }

  #failStart(error) {
    clearTimeout(this.startTimer)
    this.startReject?.(error)
    this.startResolve = null
    this.startReject = null
    this.starting = null
  }

  #workerClosed(code) {
    const error = displayError('screen_worker_stopped', `屏幕显示服务已退出 (${code})：${this.errors}`)
    if (!this.workerReady) this.#failStart(error)
    if (this.active && !this.active.submitted) this.active.reject(error)
    this.active = null
    this.worker = null
    this.workerReady = false
    this.starting = null
  }
}
