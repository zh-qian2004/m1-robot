const TERMINAL = new Set(['blocked', 'arrived', 'cancelled', 'failed', 'stop_unconfirmed'])

export function approachFailureMessage(reason) {
  const messages = {
    business_state_unavailable: '底盘状态信息未能及时更新，靠近任务无法继续。',
    current_call_unavailable: '这次召唤指令的上下文已失效，靠近任务未启动。',
    current_view_person_unavailable: '当前画面中未能确认要靠近的人。',
    vendor_head_direction_unavailable: '未能确认当前人物与头部朝向，靠近任务未启动。',
    charging_or_charger_state_unverified: '充电状态尚未确认允许移动，靠近任务无法继续。',
    robot_on_charger: '当前充电状态不允许移动，靠近任务无法继续。',
    not_on_vehicle: '机器人未处于可用的底座状态，靠近任务无法继续。',
    approach_busy: '已有靠近任务正在处理。',
    scan_unavailable: '雷达距离数据未能及时更新，靠近任务无法继续。',
    vehicle_feedback_unavailable: '轮速状态未能及时更新，靠近任务无法继续。',
    locked_target_lost: '已锁定的人物丢失，靠近任务已中断。',
    head_search_target_changed: '人物目标发生变化，靠近任务已中断。',
    head_yaw_frame_unavailable: '看到人了，但还没拿到这张画面对应的头部朝向。',
    head_yaw_calibration_unavailable: '看到人了，但相机朝向标定不可用。',
    vision_stale: '相机画面没有及时更新，靠近任务未能继续。',
    fullplan_probe_observation_stale: '相机、雷达或头部朝向的数据没有及时更新。',
    sensor_time_mismatch: '看到人了，但没有对上同一时刻的雷达数据。',
    insufficient_lidar_support: '看到人了，但雷达还没有测到那个人的距离。',
    native_target_unavailable: '这次没能确认要靠近的人。',
    native_target_time_mismatch: '厂家视觉目标的时间校验未通过，靠近任务无法继续。',
    native_target_geometric_mismatch: '看到人了，但厂家跟随服务给出的目标位置和当前测到的位置对不上。',
    native_target_visual_selection_ambiguous: '画面里有多个人，无法确认叫我的是哪一个。',
    // FullPlan uses feedback 12 for both target loss and failed recovery.
    native_target_not_found: '这次没能靠近。',
    fullplan_no_wheel_motion: '厂家跟随服务接收了任务，但没有检测到车轮转动。',
    head_tracking_busy: '头部控制正忙，靠近任务未启动。',
    native_start_unconfirmed: '厂家运动服务未确认启动，尚未确认开始靠近。',
    cancelled: '靠近任务已取消。',
  }
  return messages[reason] || '靠近失败，系统尚未提供可确认的具体原因。'
}

export function approachEventPayload(result) {
  if (!TERMINAL.has(result.state)) return null
  const arrived = result.state === 'arrived' && result.completion_confirmed === true
  let speech
  if (arrived) {
    speech = '我到了。'
  } else if (result.state === 'stop_unconfirmed' || result.reason === 'physical_stop_unconfirmed') {
    speech = result.physical_stop_confirmed === true
      ? '车轮已停稳，靠近会话是否停止还没有确认。'
      : '这次靠近已中断，底盘停稳还没有确认。'
  } else if (result.state === 'arrived') {
    speech = '这次靠近已结束，没能确认到达。'
  } else {
    const lostDuringApproach = (result.started === true || result.person_observed === true) &&
      ['native_target_unavailable', 'locked_target_lost'].includes(result.reason)
    const stopped = result.physical_stop_confirmed === true
    const stop = stopped ? (result.started === true ? '我已经停下了。' : '底盘已停稳。') : ''
    speech = lostDuringApproach
      ? (stopped ? '刚才跟丢了，我已经停下了。' : '刚才跟丢了，这次靠近已结束。')
      : approachFailureMessage(result.reason) + stop
  }
  return {
    event_id: `m1-approach-${result.operation_id}-terminal`,
    text: `本次靠近任务已结束。请逐字播报引号内的结果。不要调用工具或承诺继续靠近。「${speech}」`,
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
    const observation = {
      result,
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
      const event = approachEventPayload(observation.result)
      if (event) {
        const result = await this.publishEvent(event)
        if (result?.accepted !== true) throw new Error('Gateway did not accept approach status event')
        this.observations.delete(operationId)
        return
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
