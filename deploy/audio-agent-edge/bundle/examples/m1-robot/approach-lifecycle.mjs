const TERMINAL = new Set(['blocked', 'arrived', 'cancelled', 'failed', 'stop_unconfirmed'])

export function approachEventPayload(result) {
  const arrived = result.state === 'arrived' && result.completion_confirmed === true
  const moving = result.started === true && !TERMINAL.has(result.state)
  const text = arrived
    ? '靠近任务更新：我已经到达用户身边。只需简短告诉用户已经到了。'
    : moving
      ? '靠近任务更新：我已经找到用户并开始靠近。只需简短告诉用户我正在过去。'
      : '靠近任务更新：我没能继续靠近，并且已经停下。只需简短告诉用户没有靠近成功；不要播报传感器、规划器、内部状态或任务编号。'
  return {
    event_id: `m1-approach-${result.operation_id}-${result.state}`,
    text,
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

  async startup(initial, { startedReported = true } = {}) {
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
      this.watch(current, { startedReported })
    }
    return current
  }

  watch(result, { startedReported = result.started === true } = {}) {
    if (this.closed || !this.publishEvent || this.observations.has(result.operation_id)) return
    const observation = {
      result,
      reportedStarted: startedReported && result.started === true,
      deadline: this.now() + 90_000,
      timer: null,
    }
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
