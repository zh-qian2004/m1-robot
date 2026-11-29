const APPROACH_TOOL_NAMES = new Set(['m1_approach_caller', 'm1_approach_person'])

function compact(text) {
  return String(text || '')
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[\s，。！？、,.!?;；:：'“”"‘’]/gu, '')
}

export function isExplicitApproachIntent(text) {
  const value = compact(text)
  if (!value || /(?:不要|不用|别|不许|停止|取消)(?:再)?(?:过来|靠近|来我|到我|走到我)/u.test(value)) {
    return false
  }
  return /^(?:你好)?(?:m1|小m1)?(?:请|麻烦)?(?:你能|能不能|可以)?(?:赶紧|快点|快)?(?:过来(?:找我)?|来我(?:这边|这里|身边)|到我(?:这边|这里|身边)来?|靠近我|走到我(?:这边|这里|身边)来?)(?:吧|一下|吗|可以吗|好吗|行吗)?$/u.test(value)
}

export class ApproachIntentBridge {
  constructor({ tools, delayMs = 250, toolFallbackDelayMs = 3_000,
    setTimer = setTimeout, clearTimer = clearTimeout,
    onResult = () => {} } = {}) {
    if (!tools?.approachCallerForTurn) throw new TypeError('approach tools are required')
    Object.assign(this, { tools, delayMs, toolFallbackDelayMs, setTimer, clearTimer, onResult })
    this.pending = new Map()
    this.handled = new Set()
  }

  observe(event = {}, metadata = {}) {
    if (metadata.replayed) return
    const turnId = String(event.turnId || event.turn_id || '')
    if (!turnId) return
    const toolName = String(event.name || '').replace(/^client\.tool\./u, '')
    if (event.type === 'tool.call' && event.status === 'received'
      && APPROACH_TOOL_NAMES.has(toolName)) {
      if (toolName !== 'm1_approach_caller') {
        this.#cancel(turnId)
        this.handled.add(turnId)
        return
      }
      // The model can issue the tool call before the final transcript and
      // speaker segment have reached the local turn store.  Keep a delayed,
      // idempotent retry instead of treating receipt of the call as proof that
      // the caller-bound Dashboard request actually started.
      this.#schedule(turnId, this.toolFallbackDelayMs, { replace: true })
      return
    }
    if (event.type !== 'transcript.final' || event.role !== 'user'
      || !isExplicitApproachIntent(event.content) || this.handled.has(turnId)
      || this.pending.has(turnId)) return
    this.#schedule(turnId, this.delayMs)
  }

  #schedule(turnId, delayMs, { replace = false } = {}) {
    if (this.handled.has(turnId)) return
    if (this.pending.has(turnId)) {
      if (!replace) return
      this.#cancel(turnId)
    }
    const timer = this.setTimer(() => {
      this.pending.delete(turnId)
      if (this.handled.has(turnId)) return
      this.handled.add(turnId)
      Promise.resolve(this.tools.approachCallerForTurn({
        turnId,
        reason: 'explicit voice request to approach the current caller',
      })).then(
        result => this.onResult({ turnId, result }),
        error => this.onResult({ turnId, error }),
      )
    }, delayMs)
    timer?.unref?.()
    this.pending.set(turnId, timer)
    while (this.handled.size > 64) this.handled.delete(this.handled.values().next().value)
  }

  close() {
    for (const timer of this.pending.values()) this.clearTimer(timer)
    this.pending.clear()
    this.handled.clear()
  }

  #cancel(turnId) {
    const timer = this.pending.get(turnId)
    if (timer !== undefined) this.clearTimer(timer)
    this.pending.delete(turnId)
  }
}
