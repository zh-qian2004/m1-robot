import { createHash, randomUUID } from 'node:crypto'
import { SpeakerTurnStore } from './speaker-turn-store.mjs'

function addListener(socket, type, listener) {
  if (typeof socket.on === 'function') socket.on(type, listener)
  else socket.addEventListener(type, listener)
}

function asBuffer(value) {
  if (Buffer.isBuffer(value)) return value
  if (value instanceof ArrayBuffer) return Buffer.from(value)
  if (ArrayBuffer.isView(value)) return Buffer.from(value.buffer, value.byteOffset, value.byteLength)
  return Buffer.from(value)
}

function jsonMessage(data, isBinary) {
  if (isBinary) return null
  try { return JSON.parse(asBuffer(data).toString('utf8')) } catch { return null }
}

function cleanText(value, maxLength = 120) {
  return String(value ?? '').trim().slice(0, maxLength)
}

function finite(value) {
  if (value === null || value === undefined || value === '') return null
  const number = Number(value)
  return Number.isFinite(number) ? number : null
}

// The model chooses self-introduction intent. The write path additionally checks
// a narrow, literal first-person declaration in the actual source transcript.
export function isExplicitSpeakerName(text, displayName) {
  const value = String(text ?? '').normalize('NFKC').trim()
  const name = String(displayName ?? '').normalize('NFKC').trim()
  if (!name || name.length > 120 || !value || value.length > 1600
    || /[\u0000-\u001f\u007f]/u.test(name)
    || /["“”「」『』]/u.test(value)
    || /(?:他说|她说|他们说|转述|引用|假设|假如|如果|举.{0,3}例|例子|示例|开玩笑|假名|台词|扮演|pretend|suppose|for example|he said|she said|they said|quote)/iu.test(value)
    || /(?:^|[，,。.!！;；])[^，,。.!！;；]{1,30}(?:说|说道|表示|自称)\s*[，,:：]/u.test(value)
    || /(?:是吗|不是吗|对不对|对吗|没错吧|是不是|对吧|好吗|好不好|可以吗|行吗)\s*[?？]*\s*$/u.test(value)) return false
  const declarations = []
  for (const match of value.matchAll(/([^，,。.!！;；?？\n]+)([，,。.!！;；?？\n]*)/gu)) {
    const clause = match[1].trim()
    const candidate = clause.match(/^(?:(?:请)?记住\s*)?(?:我叫|我的名字(?:叫|是)|(?:你|您)可以叫我|(?:以后|今后)(?:请)?叫我|(?:请)?叫我|我是)\s*(.+)$/u)?.[1]
      ?? clause.match(/^(?:my name is|(?:please |you can )?call me|i['’]m)\s+(.+)$/iu)?.[1]
    if (!candidate) continue
    if (/[?？]/u.test(match[2]) || /(?:吗|呢|么|好不好|是不是|还是|的朋友|的同事|的家人|的名字|的爸爸|的妈妈|的哥哥|的姐姐|的弟弟|的妹妹)/u.test(candidate)) return false
    declarations.push(candidate.trim())
  }
  return declarations.length > 0 && declarations.every(candidate => candidate.toLocaleLowerCase() === name.toLocaleLowerCase())
}

function identityRecord(event, receivedAtMs) {
  return Object.freeze({
    status: cleanText(event.status, 40) || 'unknown',
    speaker_id: cleanText(event.speaker_id, 80) || null,
    display_name: cleanText(event.display_name, 120) || null,
    role: cleanText(event.role, 40) || null,
    confidence: finite(event.confidence),
    threshold: finite(event.threshold),
    reason: cleanText(event.reason, 80) || null,
    margin: finite(event.margin),
    speaker_turn_id: cleanText(event.speaker_turn_id, 120) || null,
    audio_start_sequence: finite(event.audio_start_sequence),
    audio_end_sequence: finite(event.audio_end_sequence),
    audio_ms: finite(event.audio_ms),
    identity_ready_ms: finite(event.identity_ready_ms),
    occurred_at: finite(event.occurred_at),
    received_at_ms: receivedAtMs,
  })
}

export class SpeakerServiceError extends Error {
  constructor(code, message, { status, detail } = {}) {
    super(message)
    this.name = 'SpeakerServiceError'
    this.code = code
    this.status = status
    this.detail = detail
  }
}

export class SpeakerIdentityBridge {
  constructor({ baseUrl, eventUrl, WebSocketImpl, fetchImpl = globalThis.fetch,
    onStatus = () => {}, now = Date.now, turnStorePath = '', sessionId = 'main', readOnlyTurnStore = false,
    timeoutMs = 5_000,
    queryWaitMs = 2000, queryPollMs = 100,
    reconnectMinMs = 500, reconnectMaxMs = 5_000 } = {}) {
    if (!baseUrl || !eventUrl || !WebSocketImpl || typeof fetchImpl !== 'function') {
      throw new TypeError('SpeakerIdentityBridge configuration is incomplete')
    }
    Object.assign(this, {
      baseUrl: String(baseUrl).replace(/\/$/, ''), eventUrl, WebSocketImpl, fetchImpl,
      onStatus, now, timeoutMs, readOnlyTurnStore, queryWaitMs, queryPollMs,
      reconnectMinMs, reconnectMaxMs,
    })
    this.socket = null
    this.stopped = true
    this.ready = false
    this.reconnectDelay = reconnectMinMs
    this.reconnectTimer = null
    this.latestIdentity = null
    this.turnStore = new SpeakerTurnStore({ path: turnStorePath, sessionId, now })
    this.metrics = {
      received: 0, verified: 0, unknown: 0, errors: 0, reconnects: 0,
    }
  }

  start() {
    if (!this.stopped) return
    this.stopped = false
    this.#connect()
  }

  stop() {
    this.stopped = true
    this.ready = false
    clearTimeout(this.reconnectTimer)
    this.reconnectTimer = null
    const socket = this.socket
    this.socket = null
    socket?.close?.()
  }

  async status() { return this.#request('/api/speakers/status') }

  async list() { return this.#request('/api/speakers') }

  async beginEnrollment({ speaker_id, display_name = '', role = 'guest' } = {}) {
    const id = cleanText(speaker_id, 80)
    const name = cleanText(display_name, 120)
    if (!id && !name) {
      return {
        active: false,
        status: 'needs_input',
        required_fields: ['display_name'],
        user_message: '请先告诉我这位新说话人的名字。',
        guidance: 'Ask for the name and wait. Capture has not started; do not retry unchanged arguments.',
      }
    }
    const speakerId = id || `speaker-${randomUUID()}`
    const result = await this.#request('/api/speakers/enroll/start', {
      method: 'POST',
      body: { speaker_id: speakerId, display_name: name || id, role: cleanText(role, 40) || 'guest' },
    })
    return {
      ...result,
      speaker_id: result?.speaker_id || speakerId,
      guidance: result?.active === true
        ? 'Capture has started. Ask the user to speak naturally; enrollment completes automatically. This is not enrollment success yet.'
        : 'Capture was not confirmed. Do not announce that recording has started.',
    }
  }

  async finishEnrollment() {
    return this.#request('/api/speakers/enroll/finish', { method: 'POST' })
  }

  async cancelEnrollment() {
    return this.#request('/api/speakers/enroll/cancel', { method: 'POST' })
  }

  async deleteProfile(speakerId) {
    return this.#request(`/api/speakers/${encodeURIComponent(String(speakerId || ''))}`, {
      method: 'DELETE',
    })
  }

  async manage({ action, speaker_id, display_name = '', role = 'guest' } = {}) {
    if (action === 'enroll') {
      return this.beginEnrollment({ speaker_id, display_name, role })
    }
    if (action === 'cancel_enrollment') return this.cancelEnrollment()
    if (action === 'list') return this.list()
    if (action === 'delete') {
      if (!String(speaker_id || '').trim()) {
        throw new SpeakerServiceError(
          'speaker_id_required',
          'speaker_id is required when deleting a speaker profile',
        )
      }
      return this.deleteProfile(speaker_id)
    }
    throw new SpeakerServiceError(
      'invalid_speaker_action',
      `Unsupported speaker management action: ${String(action || '')}`,
    )
  }

  async bindSpeakerIdentity({ display_name, turn_id } = {}) {
    const name = typeof display_name === 'string' ? display_name.normalize('NFKC').trim() : ''
    const unavailable = (reason, details = {}) => ({ status: 'unavailable', reason,
      guidance: '这次姓名与声纹尚未绑定。按实际原因简短说明；不在本轮重复调用，不启动注册或要求朗读。', ...details })
    if (!name || name.length > 120 || /[\u0000-\u001f\u007f]/u.test(name)) return unavailable('invalid_display_name')
    if (turn_id !== undefined && (typeof turn_id !== 'string' || !turn_id.trim() || turn_id.length > 200)) return unavailable('invalid_turn_id')
    if (this.readOnlyTurnStore) this.turnStore.load()
    // Pin before waiting: a later person must not inherit this declaration.
    const sourceId = turn_id ?? this.turnStore.turns.at(-1)?.id
    if (!sourceId) return unavailable('turn_not_found')
    const deadline = performance.now() + Math.min(5000, Math.max(0, this.queryWaitMs))
    let source, evidence
    do {
      if (this.readOnlyTurnStore) this.turnStore.load()
      source = this.turnStore.turns.find(turn => turn.id === sourceId)
      if (!source) return unavailable('turn_not_found', { turn_id: sourceId })
      const age = this.now() - (source.end ?? source.start)
      if (!Number.isFinite(age) || age < 0 || age > 120000) return unavailable('identity_claim_expired', { turn_id: sourceId })
      if (source.transcript_status !== 'pending'
        && (source.transcript_status !== 'valid' || !isExplicitSpeakerName(source.text, name))) {
        return unavailable('explicit_self_report_required', { turn_id: sourceId })
      }
      evidence = this.turnStore.bindingEvidence(sourceId)
      if (evidence.status !== 'pending') break
      const remaining = deadline - performance.now()
      if (remaining <= 0) return unavailable('identity_evidence_timeout', { turn_id: sourceId })
      await new Promise(resolve => setTimeout(resolve, Math.min(Math.max(1, this.queryPollMs), remaining)))
    } while (true)
    if (evidence.status !== 'available') return unavailable(evidence.reason, { turn_id: sourceId })
    if (!isExplicitSpeakerName(source.text, name)) return unavailable('explicit_self_report_required', { turn_id: sourceId })
    const claimId = createHash('sha256').update(JSON.stringify([this.turnStore.sessionId, sourceId, name])).digest('hex')
    const result = await this.#request('/api/speakers/identity/bind', { method: 'POST', body: {
      claim_id: claimId, display_name: name, turn_id: sourceId,
      speaker_turn_ids: evidence.speaker_turn_ids, claim_text: source.text,
    } })
    if (result?.status === 'bound' && !this.readOnlyTurnStore) this.turnStore.speakerEvent({
      type: 'speaker.identity_bound', ...result,
    })
    return { ...result, turn_id: sourceId, guidance: result?.status === 'bound'
      ? '姓名与该轮声纹已保存关联，可简短确认已经记住；这是用户自报姓名，声纹角色和权限未改变。'
      : result?.status === 'pending'
        ? '姓名声明已暂存，尚未绑定声纹。只说明正在等待本轮声纹自动归档，不宣称已经记住身份，不轮询或启动注册。'
        : result?.status === 'conflict'
          ? '姓名与现有档案冲突，尚未更改；按返回原因说明，不合并或覆盖其他档案。'
          : '姓名尚未与声纹绑定；按返回原因说明，不宣称成功，不启动采样。' }
  }

  currentSpeaker() {
    return this.querySpeaker({ target: 'current' })
  }

  querySpeaker(args = {}) {
    return this.turnStore.query(args, { refresh: this.readOnlyTurnStore })
  }

  async querySpeakerWhenReady(args = {}) {
    if (this.readOnlyTurnStore) this.turnStore.load()
    const questionTurnId = this.turnStore.turns.at(-1)?.id
    const deadline = performance.now() + Math.min(5000, Math.max(0, this.queryWaitMs))
    let referenceTurnId
    let result
    do {
      result = this.turnStore.query(args, { refresh: this.readOnlyTurnStore, questionTurnId, referenceTurnId })
      const question = this.turnStore.turns.find(t => t.id === questionTurnId)
      if (!referenceTurnId && question?.transcript_status !== 'pending') referenceTurnId = result.turn_id
      if (result.status !== 'pending' && question?.transcript_status !== 'pending') return result
      const remaining = deadline - performance.now()
      if (remaining <= 0) break
      await new Promise(resolve => setTimeout(resolve, Math.min(Math.max(1, this.queryPollMs), remaining)))
    } while (true)
    return { ...result, status: 'pending', reason: 'processing_timeout',
      guidance: '本次已限时等待，身份或目标轮次仍未就绪。请直接说明暂时无法确认，不要在本轮重复调用工具。' }
  }

  queryUtterance(args = {}) {
    return this.turnStore.queryUtterance(args, { refresh: this.readOnlyTurnStore })
  }

  async approachUtterance({ turnId } = {}) {
    const deadline = performance.now() + Math.min(2500, Math.max(0, this.queryWaitMs))
    let result
    do {
      result = this.turnStore.approachUtterance(turnId, { refresh: this.readOnlyTurnStore })
      if (result.status !== 'pending') return result
      const remaining = deadline - performance.now()
      if (remaining <= 0) break
      await new Promise(resolve => setTimeout(resolve, Math.min(Math.max(1, this.queryPollMs), remaining)))
    } while (true)
    return { ...result, status: 'needs_target', started: false, completion_confirmed: false }
  }

  observeGatewayEvent(event = {}) {
    if (!this.readOnlyTurnStore) this.turnStore.observe(event)
  }

  async #request(path, { method = 'GET', body } = {}) {
    let response
    try {
      response = await this.fetchImpl(new URL(path, `${this.baseUrl}/`), {
        method,
        headers: body === undefined ? {} : { 'content-type': 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal: AbortSignal.timeout(this.timeoutMs),
      })
    } catch (error) {
      throw new SpeakerServiceError(
        error?.name === 'TimeoutError' ? 'speaker_service_timeout' : 'speaker_service_unavailable',
        error?.message || 'Speaker service is unavailable',
      )
    }
    let payload = null
    try { payload = await response.json() } catch { /* preserve HTTP status below */ }
    if (!response.ok) {
      const detail = payload?.detail ?? payload
      const validation = Array.isArray(detail)
        ? detail.map(item => `${(item.loc || []).join('.')}: ${String(item.msg || item.type || 'invalid value')}`).join('; ')
        : null
      throw new SpeakerServiceError(
        `speaker_service_http_${response.status}`,
        typeof detail === 'string' ? detail
          : validation || `Speaker service returned HTTP ${response.status}`,
        { status: response.status, detail },
      )
    }
    return payload
  }

  #connect() {
    if (this.stopped) return
    this.onStatus({ component: 'speaker_identity', state: 'connecting' })
    const socket = new this.WebSocketImpl(this.eventUrl)
    this.socket = socket
    addListener(socket, 'open', () => {
      if (this.socket !== socket || this.stopped) return
      this.reconnectDelay = this.reconnectMinMs
      this.onStatus({ component: 'speaker_identity', state: 'connected' })
    })
    addListener(socket, 'message', (data, isBinary) => {
      if (this.socket !== socket || this.stopped) return
      const event = jsonMessage(data, isBinary)
      if (!event) return
      if (!this.readOnlyTurnStore) this.turnStore.speakerEvent(event)
      if (event.type === 'speaker.status') {
        this.ready = event.ready === true
        this.onStatus({
          component: 'speaker_identity',
          state: this.ready ? 'ready' : 'degraded',
          error: event.last_error || undefined,
        })
      } else if (event.type === 'speaker.identity') {
        this.#handleIdentity(event)
      }
    })
    addListener(socket, 'error', error => {
      if (this.socket !== socket) return
      this.metrics.errors += 1
      this.onStatus({ component: 'speaker_identity', state: 'error', error })
    })
    addListener(socket, 'close', () => {
      if (this.socket !== socket) return
      this.socket = null
      this.ready = false
      if (!this.readOnlyTurnStore) {
        this.turnStore.ready = false
        this.turnStore.save()
      }
      if (this.stopped) return
      this.metrics.reconnects += 1
      this.onStatus({ component: 'speaker_identity', state: 'disconnected' })
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null
        this.#connect()
      }, this.reconnectDelay)
      this.reconnectTimer.unref?.()
      this.reconnectDelay = Math.min(this.reconnectMaxMs, this.reconnectDelay * 2)
    })
  }

  #handleIdentity(event) {
    const identity = identityRecord(event, this.now())
    this.latestIdentity = identity
    this.metrics.received += 1
    if (identity.status === 'verified') this.metrics.verified += 1
    else this.metrics.unknown += 1
    this.onStatus({
      component: 'speaker_identity',
      state: 'ready',
      identityStatus: identity.status,
    })
  }
}

export { identityRecord }
