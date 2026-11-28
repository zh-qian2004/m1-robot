const TERMINAL = new Set(['blocked', 'arrived', 'cancelled', 'failed', 'stop_unconfirmed'])

export function approachEventPayload(result) {
  const fields = ['operation_id', 'state', 'reason', 'blocking_reasons', 'started', 'accepted',
    'completion_confirmed', 'physical_stop_confirmed', 'native_stop_confirmed', 'stop_distance_m']
  const data = Object.fromEntries(fields.filter(key => result[key] !== undefined).map(key => [key, result[key]]))
  return {
    event_id: `m1-approach-${result.operation_id}-${result.state}`,
    text: `机器人接近任务状态（事实数据）：${JSON.stringify(data)}。这是先前任务的状态通知。请根据当前对话决定是否简短告知用户；acquiring/warming 仅表示确认对象，started=true 才表示开始接近，只有 arrived 且 completion_confirmed=true 才能说已到达。按具体原因说明 blocked/failed；不要据此再次下发动作。`,
    delivery_hint: 'respond',
  }
}

// This observer only reads the local controller. It never issues movement or cancellation.
export class ApproachLifecycle {
  constructor({ dashboard, publishEvent = null, now = Date.now,
    delay = ms => new Promise(resolve => setTimeout(resolve, ms)), startupMs = 3_000,
    pollMs = 250, schedule = (fn, ms) => setTimeout(fn, ms), unschedule = clearTimeout } = {}) {
    Object.assign(this, { dashboard, publishEvent, now, delay, startupMs, pollMs, schedule, unschedule })
    this.observations = new Map()
    this.closed = false
  }

  async startup(initial) {
    let current = initial
    const deadline = this.now() + this.startupMs
    while (current?.operation_id && !current.started && !TERMINAL.has(current.state) && this.now() < deadline) {
      await this.delay(Math.min(this.pollMs, deadline - this.now()))
      const remaining = deadline - this.now()
      if (remaining <= 0) break
      try {
        const next = await this.dashboard.approachStatus(current.operation_id, { timeoutMs: Math.min(1_000, remaining) })
        if (next?.operation_id !== initial.operation_id) throw new Error('Approach status operation id mismatch')
        current = next
      } catch (error) {
        current = { ...current, status_check_error: error?.message || String(error) }
        break
      }
    }
    if (current?.operation_id && !TERMINAL.has(current.state)) {
      current = { ...current, startup_observation_pending: current.started !== true }
      this.watch(current)
    }
    return current
  }

  watch(result) {
    if (this.closed || !this.publishEvent || this.observations.has(result.operation_id)) return
    const observation = { result, reportedStarted: result.started === true, deadline: this.now() + 90_000, timer: null }
    this.observations.set(result.operation_id, observation)
    this.#schedule(observation)
  }

  #schedule(observation) {
    observation.timer = this.schedule(() => {
      observation.timer = null
      this.poll(observation.result.operation_id).catch(() => {})
    }, Math.max(500, this.pollMs))
    observation.timer?.unref?.()
  }

  async poll(operationId) {
    const observation = this.observations.get(operationId)
    if (!observation || this.closed) return
    try {
      if (!TERMINAL.has(observation.result.state)) {
        const next = await this.dashboard.approachStatus(operationId, { timeoutMs: 1_000 })
        if (next?.operation_id !== operationId) throw new Error('Approach status operation id mismatch')
        observation.result = next
      }
      const current = observation.result
      if (TERMINAL.has(current.state) || (current.started === true && !observation.reportedStarted)) {
        const result = await this.publishEvent(approachEventPayload(current))
        if (result?.accepted !== true) throw new Error('Gateway did not accept approach status event')
        observation.reportedStarted = current.started === true
        if (TERMINAL.has(current.state)) {
          this.observations.delete(operationId)
          return
        }
      }
    } catch { /* Retry a pending event after reconnect; never substitute a fabricated terminal state. */ }
    if (this.closed || !this.observations.has(operationId)) return
    if (this.now() >= observation.deadline) {
      this.observations.delete(operationId)
      return
    }
    this.#schedule(observation)
  }

  close() {
    this.closed = true
    for (const observation of this.observations.values()) this.unschedule(observation.timer)
    this.observations.clear()
  }
}
