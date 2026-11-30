import { DashboardError, enabledCommands } from './dashboard-client.mjs'
import { M1_EMOTIONS } from './expression-bridge.mjs'
import { ApproachToolContext, approachRequestId, resolveApproachUtterance } from './approach-context.mjs'
import { ApproachLifecycle } from './approach-lifecycle.mjs'

const ACTION_ACK = '用户明确要求执行本动作时，禁止预先调用 m1_get_state、m1_get_motion_status、m1_get_vehicle_status 或其他状态查询工具；安全预检查由本动作工具和 Dashboard 内部完成。立即调用动作工具。当动作需要明显等待时，可用自然且极短的表达告知用户。'

const MOVE_IDS = Object.freeze({
  forward: 'move_forward',
  backward: 'move_backward',
  strafe_left: 'strafe_left',
  strafe_right: 'strafe_right',
  rotate_left: 'rotate_left',
  rotate_right: 'rotate_right',
})

const WHEELED_UNSUPPORTED_DIRECTIONS = new Set([
  'rotate_left', 'rotate_right',
])

const TERMINAL_MOTION_PHASES = new Set([
  'completed', 'timed_out', 'vendor_rejected', 'connection_failed',
  'state_mismatch', 'cancelled',
])

const COARSE_CALLER_MOVE_MS = Object.freeze({
  // The wheeled base has a visible command-to-wheel ramp. A 1.5 s hold could
  // be stopped before the cart had produced useful motion.
  forward: 3_000,
  strafe_left: 700,
  strafe_right: 700,
})

// FullPlan acquisition can be accepted before asynchronous sensor pairing
// finishes.  These terminal reasons mean the base never started and the
// existing single-person visual fallback may still provide useful motion.
// Safety, charging and ownership failures are intentionally excluded.
const COARSE_CALLER_ACQUISITION_FALLBACKS = new Set([
  'head_pose_feedback_gap',
  'head_pose_stale',
  'lidar_stale',
  'native_target_unavailable',
  'range_history_unavailable',
  'scan_unavailable',
  'sensor_time_mismatch',
  'vision_stale',
])

const VEHICLE_ACTIONS = Object.freeze({
  m1_mount_cart: {
    commandId: 'visual_get_on_car',
    description: `${ACTION_ACK}让 M1 通过厂商完整视觉流程上小车。仅在机器人不在小车上、未连接背部直充且小车已在机器人前方准备好时调用。返回受理状态；只有 completion_confirmed=true 才表示确实上车成功。`,
  },
  m1_dismount_cart: {
    commandId: 'get_off_car',
    description: `${ACTION_ACK}让 M1 从轮式小车上下车，切回双足模式。它不是“驶离充电桩”；仅在机器人已在小车上且不在充电桩上时调用。`,
  },
  m1_return_to_charging_dock: {
    commandId: 'return_to_charge',
    description: `${ACTION_ACK}让已在小车上的 M1 执行厂商完整回充流程。近距离可通过激光反光标识对接；只有业务成功事件、在车状态和硬件充电状态同时成立才确认完成。`,
  },
  m1_leave_charging_dock: {
    commandId: 'off_charger',
    description: `${ACTION_ACK}让仍在轮式小车上的 M1 驶离充电桩，机器人不会从小车上下车。仅在机器人已在小车上且正在充电桩上时调用，并确保驶离方向有足够空间。`,
  },
})

const noArguments = Object.freeze({ type: 'object', properties: {}, additionalProperties: false })

function tool(name, description, inputSchema = noArguments, responseOnSuccess = 'auto', maxCallsPerTurn) {
  // Physical actions ask the realtime model for one immediate spoken receipt.
  // If it actually speaks, a successful tool result must not repeat that receipt.
  const presentation = responseOnSuccess === 'auto' && description.startsWith(ACTION_ACK)
    ? 'if_silent' : responseOnSuccess
  return {
    name, description, inputSchema, response_on_success: presentation,
    ...(maxCallsPerTurn === undefined ? {} : { max_calls_per_turn: maxCallsPerTurn }),
  }
}

function chargingInterlock(state) {
  const battery = state?.battery
  if (!battery || typeof battery !== 'object' || Array.isArray(battery)) {
    return { known: false, blocked: true }
  }
  const raw = Number(battery.on_charger_raw)
  const isCharging = battery.is_charging === true
  const onCharger = Number.isFinite(raw) && raw > 0
  return {
    known: true,
    blocked: isCharging || onCharger,
    isCharging,
    onCharger,
    onChargerRaw: Number.isFinite(raw) ? raw : null,
    power: Number.isFinite(Number(battery.power)) ? Number(battery.power) : null,
  }
}

function vehicleMountInterlock(state) {
  const raw = state?.business?.is_on_car ?? state?.motion_control?.robot?.is_on_car
  if (raw === true || raw === 1 || raw === '1') return { known: true, onVehicle: true, raw }
  if (raw === false || raw === 0 || raw === '0') return { known: true, onVehicle: false, raw }
  return { known: false, onVehicle: null, raw: raw ?? null }
}

function summarizeOperation(result, { commandId, interaction, durationMs } = {}) {
  const accepted = result?.accepted === true
  const completionConfirmed = result?.completion_confirmed === true
  return {
    accepted,
    operation_id: result?.operation_id || result?.request_id || null,
    command_id: result?.command_id || commandId || null,
    interaction: interaction || null,
    execution_state: result?.execution_state
      || (accepted ? completionConfirmed ? 'completed' : 'running' : 'failed'),
    completion_confirmed: completionConfirmed,
    phase: result?.phase ?? null,
    ...(durationMs === undefined ? {} : { duration_ms: result?.duration_ms ?? durationMs }),
    user_message_rule: completionConfirmed
      ? 'The operation is confirmed complete.'
      : 'The command was accepted but completion is not confirmed; say it has started, not that it finished.',
  }
}

function summarizeSequence(result) {
  const state = result?.state || result?.phase || 'unknown'
  const steps = Array.isArray(result?.steps) ? result.steps.map(step => ({
    index: step.index,
    action_id: step.action_id,
    state: step.state,
    phase: step.phase ?? null,
    operation_id: step.operation_id ?? null,
  })) : []
  return {
    accepted: result?.accepted === true,
    sequence_id: result?.sequence_id || result?.operation_id || null,
    execution_state: state,
    completion_confirmed: result?.completion_confirmed === true,
    current_step_index: result?.current_step_index ?? null,
    step_count: steps.length,
    steps,
    error: result?.error || null,
    user_message_rule: state === 'completed'
      ? 'The complete action sequence is confirmed finished.'
      : state === 'failed' || state === 'cancelled'
        ? 'Say briefly that the action sequence stopped; do not claim remaining steps ran.'
        : 'The sequence has started; do not claim it has finished.',
  }
}

function inferLocomotionMode(robot = {}) {
  const wheelSpeeds = [robot.left_wheel_speed, robot.right_wheel_speed]
    .filter(value => Number.isFinite(Number(value)))
    .map(value => Math.abs(Number(value)))
  if (wheelSpeeds.some(value => value >= 10)) return 'wheeled'
  if (typeof robot.locomotion_mode === 'string') return robot.locomotion_mode
  if (robot.control_mode === 1) return 'walking'
  if (robot.control_mode === 3) return 'velocity_control'
  if (robot.control_mode === 0) return 'idle'
  return 'unknown'
}

function summarizeMotionStatus(status) {
  if (!status || typeof status !== 'object' || status.truncated) return status
  const robot = status.robot && typeof status.robot === 'object' ? status.robot : {}
  const command = status.command && typeof status.command === 'object' ? status.command : null
  const locomotionMode = inferLocomotionMode(robot)
  const wheelSpeedApplicable = typeof robot.wheel_speed_applicable === 'boolean'
    ? robot.wheel_speed_applicable
    : locomotionMode === 'wheeled' ? true : locomotionMode === 'walking' ? false : null
  const observationResult = command?.observation_result
    || (command?.motion_observed_at ? 'observed_moving' : command ? 'pending' : 'not_available')
  const movementObserved = observationResult === 'observed_moving' ? true : null
  const wheelTelemetry = wheelSpeedApplicable === true
    ? {
        applicable: true,
        left_speed: robot.left_wheel_speed ?? null,
        right_speed: robot.right_wheel_speed ?? null,
      }
    : {
        applicable: wheelSpeedApplicable,
        reason: locomotionMode === 'walking'
          ? 'M1 is in walking mode; wheel speed is not evidence of whether its legs moved.'
          : 'Wheel telemetry is not currently authoritative for locomotion.',
      }
  return {
    vendor_service: status.vendor_service ?? status.vendor?.service ?? null,
    emergency: status.emergency ?? null,
    locomotion_mode: locomotionMode,
    movement: {
      observed: movementObserved,
      observation_result: observationResult,
      evidence: Array.isArray(command?.motion_evidence) ? command.motion_evidence : [],
      interpretation: movementObserved === true
        ? 'Robot movement was confirmed by mode-appropriate telemetry.'
        : 'Movement has not been confirmed by available telemetry; this is not proof that the robot stayed still.',
    },
    command: command && {
      operation_id: command.request_id ?? null,
      command_id: command.command_id ?? null,
      phase: command.phase ?? null,
      stop_requested: command.stop_requested === true,
      detail: command.detail ?? null,
    },
    robot: {
      control_mode: robot.control_mode ?? null,
      control_mode_label: robot.control_mode_label ?? null,
      gait_type: robot.gait_type ?? null,
      gait_type_label: robot.gait_type_label ?? null,
      linear_velocity_x: robot.linear_velocity_x ?? null,
      angular_rate_z: robot.angular_rate_z ?? null,
      wheel_telemetry: wheelTelemetry,
    },
  }
}

function summarizeVisionStatus(status) {
  if (!status || typeof status !== 'object' || status.truncated) return status
  const processors = Array.isArray(status.processors) ? status.processors : []
  const processor = processors.find(item => item?.id === 'object_detection') || processors[0] || null
  const resultBus = status.result_bus && typeof status.result_bus === 'object' ? status.result_bus : {}
  const online = status.online !== false && status.status !== 'offline'
  const running = processor?.state === 'running'
  const sourceOnline = processor?.source_online === true
  const latestAgeSeconds = resultBus.latest_age_seconds ?? processor?.source_age_seconds ?? null
  const summary = !online
    ? '视觉服务离线。'
    : running && sourceOnline
      ? `视觉服务正常，目标检测正在运行，结果约为每秒 ${processor.output_rate_hz ?? 0} 帧。`
      : `视觉服务已连接，但目标检测状态为 ${processor?.state || 'unknown'}。`
  return {
    ok: online && status.status !== 'error',
    online,
    status: status.status ?? null,
    version: status.version ?? null,
    processor: processor && {
      id: processor.id ?? null,
      state: processor.state ?? null,
      source_online: processor.source_online ?? null,
      model: processor.model ?? null,
      input_rate_hz: processor.input_rate_hz ?? null,
      output_rate_hz: processor.output_rate_hz ?? null,
      latest_age_seconds: latestAgeSeconds,
      confidence_threshold: processor.confidence_threshold ?? null,
      last_error: processor.last_error ?? null,
    },
    summary,
  }
}

function normalizedPersonLocation(box) {
  if (!box || typeof box !== 'object') return null
  const x1 = Number(box.x1)
  const y1 = Number(box.y1)
  const x2 = Number(box.x2)
  const y2 = Number(box.y2)
  if (![x1, y1, x2, y2].every(Number.isFinite) || x2 <= x1 || y2 <= y1) return null
  const centerX = (x1 + x2) / 2
  const centerY = (y1 + y2) / 2
  return {
    frame: 'camera_image_normalized',
    horizontal: centerX < 1 / 3 ? 'left' : centerX > 2 / 3 ? 'right' : 'center',
    vertical: centerY < 1 / 3 ? 'upper' : centerY > 2 / 3 ? 'lower' : 'center',
    center_normalized: { x: Number(centerX.toFixed(6)), y: Number(centerY.toFixed(6)) },
    bbox_normalized: { x1, y1, x2, y2 },
  }
}

function summarizePeople(payload) {
  if (!payload || typeof payload !== 'object' || payload.truncated) return payload
  const result = payload.result && typeof payload.result === 'object' ? payload.result : {}
  const tracks = Array.isArray(result.tracks)
    ? result.tracks
    : Array.isArray(result.detections) ? result.detections : []
  const people = tracks
    .filter(item => item?.label === 'person')
    .map(item => {
      const missedFrames = Number(item?.missed_frames ?? 0)
      const trackState = item?.track_state ?? 'unknown'
      const location = normalizedPersonLocation(item?.bbox_normalized)
      return {
        track_id: item?.track_id ?? item?.id ?? null,
        tracking_state: trackState,
        visible: trackState !== 'lost' && (!Number.isFinite(missedFrames) || missedFrames === 0),
        stable: trackState === 'confirmed',
        confidence: item?.confidence ?? null,
        location,
        motion: {
          direction: item?.direction ?? null,
          velocity_normalized_per_second: item?.velocity_normalized_per_second
            ?? item?.velocity ?? null,
        },
        distance: { available: false, meters: null, source: null },
      }
    })
    .filter(person => person.visible && person.location)
  const available = payload.available === true
  const stale = payload.stale === true
  const summary = !available || stale
    ? '当前没有可靠的实时人员定位结果。'
    : people.length
      ? `当前视野中定位到 ${people.length} 人；结果是二维画面位置，尚无真实距离。`
      : '当前视野中未定位到人员。'
  return {
    ok: available && !stale,
    available,
    stale,
    age_seconds: payload.age_seconds ?? null,
    localization: {
      frame: 'camera_image_normalized',
      dimensions: 2,
      distance_available: false,
    },
    frame: {
      sequence: result.source_frame_sequence ?? null,
      width: result.source_width ?? null,
      height: result.source_height ?? null,
      received_at: result.received_at ?? null,
    },
    person_count: people.length,
    people,
    summary,
  }
}

function summarizeSoundLocalization(payload, { maxAgeMs = 2_000 } = {}) {
  const current = payload && typeof payload === 'object' ? payload : {}
  const recent = current.recent_observation
  const currentAge = current.age_ms == null ? NaN : Number(current.age_ms)
  const currentFresh = current.valid === true && current.azimuth_deg != null
    && Number.isFinite(Number(current.azimuth_deg))
    && Number.isFinite(currentAge) && currentAge >= 0 && currentAge <= maxAgeMs
  const recentAge = recent?.age_ms == null ? NaN : Number(recent.age_ms)
  const recentTtl = recent?.max_age_ms == null ? NaN : Number(recent.max_age_ms)
  const currentCalibrated = current.calibrated === true || current.calibration?.calibrated === true
  const useRecent = !currentFresh && current.online !== false && current.capture?.online !== false
    && currentCalibrated && recent?.available === true && recent.is_current === false
    && recent.observation_state === 'recent'
    && ((recent.source === 'srp_phat_empirical' && recent.calibrated_scope === 'front_calibration_height')
      || (recent.source === 'cross_spectrum_fingerprint' && recent.calibrated_scope === 'horizontal_360'))
    && Number.isFinite(recentAge) && recentAge >= 0 && recentAge <= maxAgeMs
    && Number.isFinite(recentTtl) && recentAge <= recentTtl
    && recent.azimuth_deg != null && Number.isFinite(Number(recent.azimuth_deg))
    && (current.noise_profile_id == null || recent.noise_profile_id === current.noise_profile_id)
    && (current.processing_version == null || recent.processing_version === current.processing_version)
  const source = useRecent ? { ...current, ...recent, valid: true, calibrated: true } : current
  const ageMs = source.age_ms == null ? null : Number(source.age_ms)
  const azimuth = source.azimuth_deg == null ? null : Number(source.azimuth_deg)
  const elevation = source.elevation_deg == null ? null : Number(source.elevation_deg)
  const distance = source.distance_m == null ? null : Number(source.distance_m)
  const confidence = source.confidence == null ? null : Number(source.confidence)
  const quality = source.quality_score == null ? null : Number(source.quality_score)
  const sector = source.sector_deg == null ? null : Number(source.sector_deg)
  const sectorResolution = source.sector_resolution_deg == null ? null : Number(source.sector_resolution_deg)
  const angularUncertainty = source.angular_uncertainty_deg == null ? null : Number(source.angular_uncertainty_deg)
  const empirical = source.source === 'srp_phat_empirical'
  const fingerprint = source.source === 'cross_spectrum_fingerprint'
  const calibrated = source.calibrated === true || source.calibration?.calibrated === true
  const scope = source.calibrated_scope ?? source.calibration?.scope ?? null
  const calibratedDirection = calibrated && ((empirical && scope === 'front_calibration_height')
    || (fingerprint && scope === 'horizontal_360'))
  const dashboardValid = source.valid === true
  const hasAge = Number.isFinite(ageMs) && ageMs >= 0
  const freshEnough = hasAge && ageMs <= maxAgeMs
  const valid = dashboardValid && Number.isFinite(azimuth) && freshEnough
    && (!empirical || calibratedDirection)
  const reason = valid
    ? null
    : !dashboardValid && source.reason ? source.reason
      : !hasAge ? 'age_unavailable'
        : !freshEnough ? 'stale'
        : empirical && !calibratedDirection ? 'uncalibrated'
          : Number.isFinite(azimuth) ? 'not_valid' : 'no_data'
  const directionAvailable = valid && calibratedDirection
  const direction = directionAvailable ? (azimuth > 15 ? 'left' : azimuth < -15 ? 'right' : 'front') : null
  return {
    valid,
    reason,
    observation_state: valid ? (useRecent ? 'recent' : 'current') : 'unavailable',
    is_current: valid && !useRecent,
    current_reason: current.reason ?? null,
    observed_at: useRecent ? recent.observed_at ?? null : null,
    source: source.source ?? null,
    azimuth_deg: valid ? azimuth : null,
    elevation_deg: valid && Number.isFinite(elevation) ? elevation : null,
    distance_m: valid && !empirical && !fingerprint && Number.isFinite(distance) ? distance : null,
    confidence: valid && !empirical && !fingerprint && Number.isFinite(confidence) ? confidence : null,
    quality_score: Number.isFinite(quality) && quality >= 0 && quality <= 1 ? quality : null,
    quality_is_probability: false,
    calibrated,
    calibrated_scope: scope,
    template_label: (empirical || fingerprint) && valid && typeof source.label === 'string' ? source.label.slice(0, 40) : null,
    resolution_deg: Number.isFinite(Number(source.resolution_deg)) ? Number(source.resolution_deg) : null,
    sector_deg: valid && fingerprint && Number.isFinite(sector) ? sector : null,
    sector_resolution_deg: fingerprint && Number.isFinite(sectorResolution) ? sectorResolution : null,
    angular_uncertainty_deg: valid && fingerprint && Number.isFinite(angularUncertainty)
      ? angularUncertainty : null,
    continuous_estimate: fingerprint && source.continuous_estimate === true,
    fingerprint_margin: fingerprint && Number.isFinite(Number(source.fingerprint_margin))
      ? Number(source.fingerprint_margin) : null,
    frame: source.frame || (empirical ? 'mic_array' : 'base_link'),
    age_ms: hasAge ? ageMs : null,
    max_age_ms: maxAgeMs,
    angle_convention: calibratedDirection ? 'calibrated_positive_left' : source.angle_convention ?? null,
    direction,
    direction_available: directionAvailable,
    interpretation: directionAvailable
      ? `${useRecent ? `The most recent reliable sound direction was measured ${Math.round(ageMs)} ms ago; report it as a past observation with its age. ` : ''}${fingerprint ? 'A continuous horizontal estimate interpolated from 12 recorded cross-spectrum sectors is available; angular_uncertainty_deg is a score-width heuristic, not a statistical confidence interval.' : 'A calibrated coarse sound direction is available among the three front templates at the calibration height.'} Positive azimuth is robot-left. Quality is not a correctness probability. Speaker identity and distance are unknown.`
      : valid
        ? 'A recent vendor azimuth is available. The angle sign convention is not calibrated, so do not infer left or right.'
        : 'No recent valid sound-source azimuth is available.',
  }
}

function summarizeCallerPrelock(result) {
  const status = result?.status ?? 'not_found'
  const detailedReason = typeof result?.reason === 'string' ? result.reason : null
  const publicReason = detailedReason === 'approach_busy'
    ? 'already_handling_approach'
    : detailedReason?.startsWith('vendor_')
      ? 'search_temporarily_unavailable'
      : detailedReason === 'caller_behind_not_supported'
        ? 'caller_behind_not_supported'
        : detailedReason
          ? 'caller_not_found'
          : null
  return {
    status,
    caller_found: status === 'locked',
    reason: publicReason,
    movement_started: result?.movement_started === true,
  }
}

function publicApproachReason(reason) {
  if (!reason) return null
  if (['not_on_vehicle', 'vehicle_state_unavailable'].includes(reason)) return 'robot_not_on_vehicle'
  if (['on_charger', 'robot_charging', 'charging_state_unknown',
    'charging_or_charger_state_unverified'].includes(reason)) return 'robot_on_charger'
  if (reason === 'caller_behind_not_supported') return reason
  if (reason === 'approach_busy') return 'already_handling_approach'
  if (String(reason).startsWith('vendor_') || String(reason).includes('unavailable')) {
    return 'approach_temporarily_unavailable'
  }
  return 'caller_not_found'
}

function callerUnavailable(reason = 'current_call_unavailable') {
  return {
    status: 'not_found', caller_found: false, started: false,
    completion_confirmed: false, reason,
    user_message_rule: 'Say only that you could not use the current call and stayed stopped. Do not narrate internal state.',
  }
}

function callerSearching() {
  return {
    status: 'searching', caller_found: false, started: false,
    completion_confirmed: false, reason: null,
    user_message_rule: 'Say only that you are looking for the caller. Do not claim movement or arrival.',
  }
}

function summarizeCallerApproach(result) {
  const state = result?.state
  const arrived = state === 'arrived' && result?.completion_confirmed === true
  const moving = result?.started === true && !arrived
  const terminalFailure = ['blocked', 'failed', 'cancelled', 'stop_unconfirmed'].includes(state)
  const status = arrived ? 'arrived' : moving ? 'moving' : terminalFailure ? 'not_found' : 'searching'
  return {
    status,
    caller_found: arrived || moving || ['starting', 'approaching'].includes(state),
    started: moving || arrived,
    completion_confirmed: arrived,
    reason: terminalFailure ? publicApproachReason(result?.reason) : null,
    user_message_rule: arrived
      ? 'Say only that you arrived.'
      : moving
        ? 'Say only that you found the user and are coming over.'
        : terminalFailure
          ? 'Say only that you could not approach and stayed stopped. Mention the public reason only when actionable.'
          : 'Say only that you are still looking for the user.',
  }
}

export class M1RobotTools {
  constructor({ dashboard, speakers = null, expressions = null, textDisplay = null, maxMoveMs = 3_000,
    delay = ms => new Promise(resolve => setTimeout(resolve, ms)), publishApproachEvent = null,
    approachLifecycle = null } = {}) {
    if (!dashboard) throw new TypeError('dashboard is required')
    this.dashboard = dashboard
    this.expressions = expressions
    this.speakers = speakers
    this.textDisplay = textDisplay
    this.approachContext = new ApproachToolContext()
    // Dashboard's bounded sensor acquisition window is eight seconds after
    // the synchronous head search returns.  Observe beyond that boundary so
    // a terminal pre-motion result is not mistaken for indefinite searching.
    this.approachLifecycle = approachLifecycle || new ApproachLifecycle({
      dashboard, publishEvent: publishApproachEvent, startupMs: 10_000,
    })
    this.publishApproachEvent = publishApproachEvent
    this.approachEventSequence = 0
    // A voice tool call must acknowledge immediately.  Binding the completed
    // utterance and preparing the vendor target can take several seconds, so
    // keep that work in one background job per turn.  The deterministic path
    // joins the same job instead of issuing a second request.
    this.callerJobs = new Map()
    // Keep one promise per bound utterance so the shared idempotency key also
    // covers the pre-operation HeadOnly search performed by Dashboard.
    this.callerApproaches = new Map()
    this.localApproachJob = null
    this.maxMoveMs = maxMoveMs
    this.delay = delay
    this.commands = []
    this.safeActionIds = []
    this.sequenceActionIds = []
    this.moveDirections = []
    this.vehicleActionNames = []
  }

  async initialize() {
    const capabilities = await this.dashboard.motionCapabilities()
    this.commands = enabledCommands(capabilities)
    this.safeActionIds = this.commands
      .filter(item => item.interaction !== 'hold'
        && !item.requiresConfirmation
        && !['emergency_stop', 'motion_stop'].includes(item.id))
      .map(item => item.id)
      .sort()
    const available = new Set(this.commands.map(item => item.id))
    this.moveDirections = Object.entries(MOVE_IDS)
      .filter(([, commandId]) => available.has(commandId))
      .map(([direction]) => direction)
    this.sequenceActionIds = [...new Set([
      ...this.safeActionIds,
      ...this.moveDirections.map(direction => MOVE_IDS[direction]),
    ])].sort()
    this.vehicleActionNames = Object.entries(VEHICLE_ACTIONS)
      .filter(([, action]) => available.has(action.commandId))
      .map(([name]) => name)
    return capabilities
  }

  observeGatewayEvent(event, metadata) { this.approachContext.observe(event, metadata) }
  resetActionContext() { this.approachContext.clear() }
  closeApproachObservation() { this.approachLifecycle.close() }

  definitions({ includeBackgroundTools = false } = {}) {
    const actionSchema = {
      type: 'object',
      properties: {
        action_id: {
          type: 'string',
          ...(this.safeActionIds.length ? { enum: this.safeActionIds } : {}),
          description: 'Dashboard 已启用且无需二次确认的动作 ID',
        },
        reason: { type: 'string', maxLength: 200, description: '简短说明用户为什么要求执行该动作' },
      },
      required: ['action_id'],
      additionalProperties: false,
    }
    const sequenceSchema = {
      type: 'object',
      properties: {
        steps: {
          type: 'array', minItems: 2, maxItems: 8,
          items: {
            type: 'object',
            properties: {
              action_id: {
                type: 'string',
                ...(this.sequenceActionIds.length ? { enum: this.sequenceActionIds } : {}),
              },
              duration_ms: {
                type: 'integer', minimum: 200, maximum: this.maxMoveMs, default: this.maxMoveMs,
                description: '仅方向移动步骤使用；动作步骤忽略。',
              },
              reason: { type: 'string', maxLength: 200 },
            },
            required: ['action_id'],
            additionalProperties: false,
          },
        },
        reason: { type: 'string', maxLength: 200 },
      },
      required: ['steps'],
      additionalProperties: false,
    }
    const definitions = [
      tool('m1_get_state', '查询 M1 机器人的当前电量、姿态、传感器、运动和故障状态。仅在用户明确询问当前状态时调用；禁止把本工具用作任何动作的前置检查，动作工具会自行完成安全预检查。'),
      tool('m1_get_motion_status', '查询当前运动命令、急停和运动观测。M1 可处于步态或轮式模式：步态模式下轮速不适用；“遥测未确认”不代表机器人没有移动。'),
      tool('m1_get_vehicle_status', '仅当用户明确询问小车、在车、车轮、里程、电流、故障或充电桩状态时调用。普通前进、后退、横移或转向不要先调用本工具，也不要先调用 m1_get_state；m1_move 自己完成安全预检查。'),
      tool('m1_get_vision_status', '查询 M1 视觉服务、目标检测模型和结果流是否正常。该工具不返回原始图像。'),
      tool('m1_locate_people', '定位 M1 当前摄像头视野中的人员；检测未运行时会按需启动。返回短时稳定的 track_id、二维画面位置、跟踪状态和运动方向。当前不提供真实距离；结果过期、目标丢失或 tentative 时不得声称人员仍被稳定定位。'),
      tool('m1_locate_sound', '查询 M1 最近的声源定位结果。该工具只读，不启动追踪也不移动机器人。direction_available=true 时可报告机器人水平 360° 内、以自身正前方为 0°、左正右负的连续方位；该结果由 12 个实测扇区插值得到，并同时返回扇区和估计不确定度。observation_state=recent 时这是最近一次可靠观测，应说明数据年龄，不能称为此刻正在测得。quality_score 不是正确概率，也不代表已识别说话人或距离。valid=false 时没有满足年龄限制的可靠方位；direction_available=false 时角度不可用。', {
        type: 'object',
        properties: {
          max_age_ms: {
            type: 'integer', minimum: 100, maximum: 10_000, default: 2_000,
            description: '可接受的定位结果最大年龄，毫秒。',
          },
        },
        additionalProperties: false,
      }),
      tool('m1_list_actions', '列出当前 Dashboard 已启用的机器人动作和风险、交互方式。'),
      tool('m1_stop', '立即停止 M1 当前普通运动。用户说停下、别动、停止运动时直接调用。', noArguments, 'none'),
      tool('m1_emergency_stop', '触发 M1 紧急停止。用于危险、失控、碰撞风险或用户明确要求急停的情况。', {
        type: 'object',
        properties: { reason: { type: 'string', maxLength: 200 } },
        additionalProperties: false,
      }),
      tool('m1_set_volume', '设置 M1 扬声器音量百分比。允许范围为 0–60%；更高音量会被拒绝。', {
        type: 'object',
        properties: { percent: { type: 'integer', minimum: 0, maximum: 60 } },
        required: ['percent'],
        additionalProperties: false,
      }),
    ]
    if (this.textDisplay) definitions.push(tool(
      'm1_show_text',
      '用户要求在头部屏幕显示纯文字时立即调用。工具内置中文字体并直接提交屏幕，不创建后台任务。调用成功后保持语音静默，不朗读文件路径、尺寸、字体、颜色、时长或提交状态；失败时简短说明原因。',
      {
        type: 'object',
        properties: {
          text: { type: 'string', minLength: 1, maxLength: 240 },
          duration_seconds: { type: 'integer', minimum: 5, maximum: 120, default: 30 },
          font_size: { type: 'integer', minimum: 16, maximum: 40, default: 30 },
          text_color: { type: 'string', pattern: '^#[0-9A-Fa-f]{6}$', default: '#FFFFFF' },
          background_color: { type: 'string', pattern: '^#[0-9A-Fa-f]{6}$', default: '#101820' },
        },
        required: ['text'],
        additionalProperties: false,
      },
      'none',
      1,
    ))
    if (this.speakers) {
      if (!includeBackgroundTools && process.env.M1_ENABLE_ASSOCIATED_APPROACH === '1') definitions.push(tool('m1_approach_person', '后续增强用的多传感器闭环靠近工具；仅在明确启用 M1_ENABLE_ASSOCIATED_APPROACH 时可用。当前实验室 MVP 使用 m1_approach_caller。', {
        type: 'object', properties: {
          stop_distance_m: { type: 'number', minimum: 0.3, maximum: 2,
            description: '可选的外层停止距离，范围 0.3 到 2.0 米；省略时使用 Dashboard 配置。该参数不修改厂家停止阈值，实际到达以测距及停稳为准。' },
          reason: { type: 'string', maxLength: 200 },
        }, additionalProperties: false,
      }, 'auto', 1))
      definitions.push(
        tool('m1_bind_speaker_identity', '仅在说话人本人明确自报姓名或指定称呼时调用，例如“我叫小明”“我的名字是小明”“以后叫我小明”“My name is Alex”。display_name 使用其明确给出的姓名；默认对应当前介绍轮次，确知来源轮次时可传 turn_id。工具内部完成严格声纹核对，无需先查询身份。每轮调用一次。普通聊天、第三人姓名、转述、假设和询问姓名使用各自正常交互。bound 才表示姓名与该轮声纹已持久关联；pending 只表示声明已暂存，尚未绑定；conflict/unavailable 表示未完成。按返回状态回答，不启动enroll或要求朗读，后续自动注册沿本轮证据完成关联；绑定保留声纹ID和权限。', {
          type: 'object',
          properties: {
            display_name: { type: 'string', minLength: 1, maxLength: 120, description: '本人在对应轮次明确给出的姓名或称呼。' },
            turn_id: { type: 'string', minLength: 1, maxLength: 200, description: '可省略，使用当前轮次；指定时必须是这句自我介绍的准确轮次。' },
          }, required: ['display_name'], additionalProperties: false,
        }, 'auto', 1),
        tool('m1_get_speaker', '按具体轮次查询后台声纹身份。身份问题先查本工具；普通聊天不要每轮调用。current 查询当前提问者，previous 查询上一句话（包括上一句话的分数），last_query 仅延续两分钟内的上次身份查询，turn_id 精确指定，search 按 query 原话或 subject=counting 查最近数数轮次。工具内部已限时等待；每轮调用一次，pending/unavailable 时直接说明暂时无法确认，不要轮询。verified 才确认姓名。明确问分数时报告 confidence、threshold，并核对 transcript 和时间；分数是声纹相似度，不是身份正确概率。subsequent_registrations 是该音频后来自动归档的身份，不改变原始识别结果。', {
          type: 'object',
          properties: {
            target: { type: 'string', enum: ['current', 'previous', 'search', 'last_query'], default: 'current' },
            subject: { type: 'string', enum: ['counting'], description: '查询最近数数那轮；可以定位尚无有效转写的轮次。' },
            turn_id: { type: 'string', description: '精确轮次 ID，提供后优先于 target。' },
            query: { type: 'string', description: 'search 时提供要找的历史原话片段；匹配不唯一时工具返回候选。' },
          },
          additionalProperties: false,
        }, 'auto', 1),
        tool('m1_get_utterance', '查询已记录的语音原话和转写有效性。回答刚才说了什么、数到多少之前先查本工具。search 配 subject=counting 查最近数数；previous 查上一轮；turn_id 精确指定。available 时只按该轮 transcript 回答；unavailable 时说明转写缺失，不能确认内容。', {
          type: 'object', properties: {
            target: { type: 'string', enum: ['current', 'previous', 'search', 'last_query'], default: 'previous' },
            turn_id: { type: 'string' }, query: { type: 'string' },
            subject: { type: 'string', enum: ['counting'] },
          }, additionalProperties: false,
        }, 'auto', 1),
        tool('m1_manage_speaker', '管理声纹档案。enroll：提供 display_name 即可，系统自动生成 speaker_id；未提供名字或 ID 时先询问姓名并等待。必须等工具返回 active=true 才告诉用户采集已开始，尚不能宣称注册成功；服务收集足够人声后自动完成。参数错误应按工具详情解释并补齐参数，同样参数不要重试。cancel_enrollment 取消采集；list 列出档案；delete 按用户要求删除指定 ID。', {
          type: 'object',
          properties: {
            action: { type: 'string', enum: ['enroll', 'cancel_enrollment', 'list', 'delete'] },
            speaker_id: { type: 'string', minLength: 1, maxLength: 80, description: '注册时可省略，由系统生成；删除时必填。明确重录旧档案时才复用旧 ID。' },
            display_name: { type: 'string', maxLength: 120, description: '注册新说话人时提供用户给出的姓名，例如豆包。' },
            role: { type: 'string', maxLength: 40, default: 'guest', description: '例如 owner、family 或 guest' },
          },
          required: ['action'],
          additionalProperties: false,
        }),
      )
    }
    const vehicleActionSchema = {
      type: 'object',
      properties: {
        reason: { type: 'string', maxLength: 200, description: '简短说明用户为什么要求执行该操作' },
      },
      additionalProperties: false,
    }
    const vehicleTools = this.vehicleActionNames.map(name => tool(
      name,
      VEHICLE_ACTIONS[name].description,
      vehicleActionSchema,
    ))
    definitions.splice(3, 0, ...vehicleTools)
    if (this.safeActionIds.length) {
      definitions.splice(3, 0,
        tool('m1_execute_action', `${ACTION_ACK}仅执行一个已启用、无需二次确认的 M1 预编排动作。若用户在同一句话中要求两个或更多动作按顺序执行，禁止调用本工具，必须只调用一次 m1_execute_sequence。工具在厂商受理后立即返回 operation_id；completion_confirmed=false 时只能说动作已开始，不能说已经完成。`, actionSchema))
      definitions.splice(4, 0,
        tool('m1_execute_sequence', `${ACTION_ACK}用户在同一句话中要求两个或更多动作按“先、再、然后、最后”或给定列表顺序执行时，必须只调用一次本工具，按原顺序填写 steps；禁止拆成多个 m1_execute_action 或 m1_move，也禁止并行调用。支持两个到八个已启用动作，并支持 move_forward、move_backward、strafe_left、strafe_right 等有限时长移动步骤。只有前一步确认完成才启动下一步；任一步失败就终止剩余动作；用户要求停止时取消当前及剩余步骤。例如“先前进，再后退”应提交 move_forward、move_backward 两步；“先挥手，再把手臂复位”应提交 wave_hand、hand_reset 两步。序列受理后不要再调用任何动作工具补做步骤。`, sequenceSchema, 'none', 1))
    }
    if (this.moveDirections.length) {
      definitions.splice(this.safeActionIds.length ? 4 : 3, 0,
        tool('m1_move', `${ACTION_ACK}普通方向移动直接调用本工具，不要预先调用 m1_get_vehicle_status 或 m1_get_state；本工具内部完成充电和在车模式安全预检查。用户明确要求前进或后退多少米时填写 distance_m，Dashboard 按左右轮累计里程增量闭环停止；当前计数到米的比例仍待实车标定。横移不支持 distance_m，继续按 duration_ms 限时停止。厂商受理后立即返回；completion_confirmed=false 时只能说已开始运动。步态模式下轮速为 0 不是失败。`, {
          type: 'object',
          properties: {
            direction: { type: 'string', enum: this.moveDirections },
            duration_ms: { type: 'integer', minimum: 200, maximum: this.maxMoveMs, default: this.maxMoveMs },
            distance_m: { type: 'number', minimum: 0.05, maximum: 3, description: '仅前进/后退可用；按轮累计里程闭环停止的目标距离（米）' },
            reason: { type: 'string', maxLength: 200 },
          },
          required: ['direction'],
          additionalProperties: false,
        }))
    }
    if (this.speakers) {
      definitions.splice(this.safeActionIds.length ? 4 : 3, 0,
        tool('m1_approach_caller', `${ACTION_ACK}用户说“过来”“靠近我”“到我这里来”或明确同义表达时直接调用。当前实验室 V2 假定只有一名静止用户且位于机器人前半球；工具绑定本轮讲话并优先使用厂家 FullPlan。若厂家头部接管明确失败但视觉仍看到单人，则按人物在画面左/中/右执行一次有限的厂家左移/前进/右移动作，保证初版产生实际运动；该降级动作不声称精确到达，也绝不静默退回固定向前。只按工具的 searching、moving、arrived、not_found 结果简短反馈，不播报传感器或内部规划状态。`, {
          type: 'object',
          properties: {
            reason: { type: 'string', maxLength: 200 },
          },
          additionalProperties: false,
        }))
    }
    if (includeBackgroundTools) {
      for (const definition of definitions) {
        if (definition.description.startsWith(ACTION_ACK)) {
          definition.description = definition.description.slice(ACTION_ACK.length)
        }
      }
      definitions.push(tool('m1_wait_for_motion', '等待指定 M1 运动操作进入终态，并返回最终运动观测。开放任务中每次调用 m1_move 或运动动作后都应先等待完成，再进行下一次视觉或状态观察。', {
        type: 'object',
        properties: {
          operation_id: { type: 'string', minLength: 1, description: 'm1_move 或动作工具返回的 operation_id' },
          timeout_ms: { type: 'integer', minimum: 200, maximum: 30_000, default: 10_000 },
          poll_interval_ms: { type: 'integer', minimum: 100, maximum: 1_000, default: 250 },
        },
        required: ['operation_id'],
        additionalProperties: false,
      }))
    }
    definitions.push(tool('m1_get_sequence_status', '查询当前或指定组合动作的执行状态。只有 completion_confirmed=true 才能说整组动作已完成。', {
      type: 'object', properties: { sequence_id: { type: 'string', minLength: 1 } }, additionalProperties: false,
    }))
    definitions.push(tool('m1_get_approach_status', '查询靠近指定说话人的本机闭环操作。只在 outcome 确认到达时说明已到达；blocked、needs_target、失败或取消均不能当作到达。', {
      type: 'object', properties: { operation_id: { type: 'string', minLength: 1 } }, additionalProperties: false,
    }))
    return definitions
  }

  async handle(event) {
    const name = String(event?.name || '').replace(/^client\.tool\./, '')
    const args = event?.arguments && typeof event.arguments === 'object' ? event.arguments : {}
    try {
      let output
      if (name === 'm1_set_emotion' && this.expressions) output = this.expressions.setEmotion(args)
      else if (name === 'm1_get_state') output = await this.dashboard.currentState()
      else if (name === 'm1_get_motion_status') output = summarizeMotionStatus(await this.dashboard.motionStatus())
      else if (name === 'm1_get_vehicle_status') output = await this.dashboard.vehicleStatus()
      else if (name === 'm1_get_vision_status') output = summarizeVisionStatus(await this.dashboard.visionStatus())
      else if (name === 'm1_locate_people') output = await this.#locatePeople()
      else if (name === 'm1_approach_person') output = await this.#approachPerson(args)
      else if (name === 'm1_get_approach_status') output = summarizeCallerApproach(
        await this.dashboard.approachStatus(args.operation_id))
      else if (name === 'm1_locate_sound') output = summarizeSoundLocalization(
        await this.dashboard.soundLocalization(),
        { maxAgeMs: Math.min(10_000, Math.max(100, Number(args.max_age_ms) || 2_000)) },
      )
      else if (name === 'm1_get_speaker' && this.speakers) output = await (this.speakers.querySpeakerWhenReady?.(args) ?? this.speakers.querySpeaker(args))
      else if (name === 'm1_bind_speaker_identity' && this.speakers) output = await this.speakers.bindSpeakerIdentity(args)
      else if (name === 'm1_get_utterance' && this.speakers) output = this.speakers.queryUtterance({ target: 'previous', ...args })
      else if (name === 'm1_manage_speaker' && this.speakers) output = await this.speakers.manage(args)
      else if (name === 'm1_list_actions') output = { commands: this.commands }
      else if (name === 'm1_execute_action') output = await this.#executeAction(args)
      else if (name === 'm1_execute_sequence') output = await this.#executeSequence(args)
      else if (name === 'm1_get_sequence_status') output = summarizeSequence(
        await this.dashboard.motionSequenceStatus(args.sequence_id))
      else if (Object.hasOwn(VEHICLE_ACTIONS, name)) output = await this.#executeVehicleAction(name, args)
      else if (name === 'm1_approach_caller') output = await this.#approachCaller(args)
      else if (name === 'm1_move') output = await this.#move(args)
      else if (name === 'm1_wait_for_motion') output = await this.#waitForMotion(args)
      else if (name === 'm1_stop') output = await this.stopActive('user requested stop')
      else if (name === 'm1_emergency_stop') output = await this.#emergencyStop(args)
      else if (name === 'm1_set_volume') output = await this.#setVolume(args)
      else if (name === 'm1_show_text' && this.textDisplay) output = await this.textDisplay.show(args)
      else return { status: 'unsupported', error: { code: 'unknown_m1_tool', message: `Unknown M1 tool: ${name}` } }
      if (name === 'm1_approach_caller') console.info(
        `[m1] approach_tool ${output?.status || 'unknown'} reason=${output?.reason || 'none'} started=${output?.started === true}`,
      )
      return { status: 'completed', output }
    } catch (error) {
      return {
        status: 'failed',
        error: {
          code: error instanceof DashboardError ? error.code : error?.code || 'm1_tool_failed',
          message: error?.message || String(error),
          ...(error?.detail === undefined ? {} : { detail: error.detail }),
        },
      }
    }
  }

  async #executeAction(args) {
    if (!this.safeActionIds.includes(args.action_id)) {
      throw new DashboardError('action_not_available', `Action is not available to the voice agent: ${args.action_id}`)
    }
    const command = this.commands.find(item => item.id === args.action_id)
    const result = await this.dashboard.command(args.action_id, {
      reason: args.reason || 'qwen audio agent action',
    })
    return summarizeOperation(result, {
      commandId: args.action_id,
      interaction: command?.interaction || 'trigger',
    })
  }

  async #executeSequence(args) {
    if (!Array.isArray(args.steps) || args.steps.length < 2 || args.steps.length > 8) {
      throw new DashboardError('invalid_sequence', 'A sequence requires two to eight actions')
    }
    const steps = args.steps.map(step => {
      if (typeof step === 'string') step = { action_id: step }
      const actionId = step?.action_id || MOVE_IDS[step?.direction]
      const isMove = Object.values(MOVE_IDS).includes(actionId)
      return {
        ...step,
        action_id: actionId,
        ...(isMove && step?.duration_ms === undefined ? { duration_ms: this.maxMoveMs } : {}),
      }
    })
    for (const step of steps) {
      if (!this.sequenceActionIds.includes(step?.action_id)) {
        throw new DashboardError('action_not_available', `Action is not available to the voice agent: ${step?.action_id}`)
      }
    }
    const result = await this.dashboard.sequence(steps, {
      reason: args.reason || 'qwen audio agent motion sequence',
    })
    return summarizeSequence(result)
  }

  async #approachPerson(args) {
    const context = this.approachContext.take(args)
    if (!context || !this.speakers?.approachUtterance) return {
      status: 'needs_target', reason: 'trusted_voice_turn_unavailable', started: false, completion_confirmed: false,
    }
    const distance = args.stop_distance_m
    if (distance !== undefined && (typeof distance !== 'number' || !Number.isFinite(distance) || distance < 0.3 || distance > 2)) {
      throw new DashboardError('invalid_stop_distance', '停止距离需在 0.3 到 2.0 米之间；实际到达以测距及停稳为准。')
    }
    const binding = await this.speakers.approachUtterance({ turnId: context.turnId })
    if (binding.status !== 'ready') return binding
    if (!this.approachContext.isCurrent(context)) return {
      status: 'needs_target', reason: 'voice_turn_superseded', started: false, completion_confirmed: false,
    }
    const operation = await this.dashboard.approachPerson({
      client_request_id: approachRequestId(binding.utterance.session_id, context.callId),
      reason: String(args.reason || 'voice requested approach to the current speaker').slice(0, 200),
      ...(distance === undefined ? {} : { stop_distance_m: distance }), utterance: binding.utterance,
    })
    return this.approachLifecycle.startup(operation)
  }

  async #executeVehicleAction(name, args) {
    if (!this.vehicleActionNames.includes(name)) {
      throw new DashboardError('vehicle_action_not_available', `Vehicle action is not available: ${name}`)
    }
    const action = VEHICLE_ACTIONS[name]
    const command = this.commands.find(item => item.id === action.commandId)
    const result = await this.dashboard.command(action.commandId, {
      reason: args.reason || `qwen audio agent ${name}`,
    })
    return summarizeOperation(result, {
      commandId: action.commandId,
      interaction: command?.interaction || 'workflow',
    })
  }

  async #move(args) {
    const commandId = MOVE_IDS[args.direction]
    if (!commandId || !this.moveDirections.includes(args.direction)) {
      throw new DashboardError('invalid_direction', `Unsupported or unavailable direction: ${args.direction}`)
    }
    await this.#assertLocomotionAllowed(args.direction)
    const distanceM = args.distance_m === undefined ? undefined : Number(args.distance_m)
    if (distanceM !== undefined && !['forward', 'backward'].includes(args.direction)) {
      throw new DashboardError('distance_not_supported', 'distance_m is supported only for forward/backward movement')
    }
    const durationMs = Math.min(this.maxMoveMs, Math.max(200, Number(args.duration_ms) || this.maxMoveMs))
    const result = await this.dashboard.command(commandId, {
      reason: args.reason || `qwen audio agent bounded move ${args.direction}`,
      ...(distanceM === undefined ? { durationMs } : { distanceM }),
    })
    return {
      ...summarizeOperation(result, { commandId, interaction: 'hold', durationMs }),
      direction: args.direction,
      safety_owner: 'dashboard',
      automatic_stop: true,
      ...(distanceM === undefined ? {} : { distance_m: distanceM, stop_basis: 'wheel_mileage' }),
    }
  }

  async #approachCaller(args) {
    const context = this.approachContext.take(args)
    if (!context || !this.speakers?.approachUtterance) return callerUnavailable()
    const queuedAt = Date.now()
    const pending = this.#callerJob({
      turnId: context.turnId,
      reason: args.reason,
      isCurrent: () => this.approachContext.isCurrent(context),
    })
    pending.then(
      result => {
        console.info(
          `[m1] approach_background ${result?.status || 'unknown'} reason=${result?.reason || 'none'} started=${result?.started === true} duration_ms=${Date.now() - queuedAt}`,
        )
        this.#publishCallerTerminal(result, context.turnId).catch(() => {})
      },
      error => console.error(
        `[m1] approach_background failed code=${error?.code || 'm1_tool_failed'} duration_ms=${Date.now() - queuedAt}`,
      ),
    )
    return callerSearching()
  }

  async #publishCallerTerminal(result, turnId) {
    if (typeof this.publishApproachEvent !== 'function') return
    const failed = result?.status === 'not_found'
    const coarseMoved = result?.reason === 'coarse_visual_fallback' && result?.started === true
    if (!failed && !coarseMoved) return
    this.approachEventSequence += 1
    const text = coarseMoved
      ? 'Approach update: the robot physically moved toward the visible caller and the bounded move has stopped. Briefly tell the user it moved closer, but do not claim precise arrival.'
      : 'Approach update: the robot could not physically confirm the requested approach and has stayed stopped or was told to stop. Briefly tell the user that movement failed; do not narrate internal sensors or task identifiers.'
    await this.publishApproachEvent({
      event_id: `m1-caller-${String(turnId || 'unknown')}-${this.approachEventSequence}`,
      text,
      delivery_hint: 'respond',
    })
  }

  async approachCallerForTurn({ turnId, reason } = {}) {
    const trustedTurnId = String(turnId || '').trim()
    if (!trustedTurnId || !this.speakers?.approachUtterance) {
      return callerUnavailable()
    }
    return this.#callerJob({ turnId: trustedTurnId, reason })
  }

  approachVisibleCaller({ reason } = {}) {
    if (this.localApproachJob) return this.localApproachJob
    const pending = (async () => {
      const moveReason = reason || 'local explicit approach command for the single visible caller'
      const captured = await this.#localIntentUtterance()
      if (captured?.binding?.status === 'ready') {
        return this.#startCallerApproach(
          captured.binding, `local-intent:${captured.turnId}`, moveReason,
        )
      }
      return this.#coarseCallerMotion(moveReason)
    })().catch(error => {
      if (!(error instanceof DashboardError)) throw error
      return callerUnavailable(publicApproachReason(error.code))
    }).finally(() => {
      if (this.localApproachJob === pending) this.localApproachJob = null
    })
    this.localApproachJob = pending
    return pending
  }

  async #localIntentUtterance() {
    const store = this.speakers?.turnStore
    if (!store || !Array.isArray(store.turns) || !Array.isArray(store.segments)) return null
    const deadline = Date.now() + 2_500
    let result = null
    do {
      const turnId = this.approachContext.turnId
      if (turnId) {
        result = resolveApproachUtterance({
          turns: store.turns, segments: store.segments,
          sessionId: store.sessionId, turnId, now: store.now?.() ?? Date.now(),
          requireTranscript: false,
        })
        if (result.status === 'ready') return { binding: result, turnId }
      }
      if (Date.now() >= deadline) return result ? { binding: result, turnId: this.approachContext.turnId } : null
      await this.delay(100)
    } while (true)
  }

  #callerJob({ turnId, reason, isCurrent = null }) {
    const existing = this.callerJobs.get(turnId)
    if (existing) return existing
    const pending = (async () => {
      const binding = await this.speakers.approachUtterance({ turnId })
      if (binding.status !== 'ready') return callerUnavailable(
        binding.status === 'pending' ? 'current_call_not_ready' : 'current_call_unavailable')
      if (isCurrent && !isCurrent()) return callerUnavailable()
      return this.#startCallerApproach(binding, `caller-turn:${turnId}`, reason)
    })()
    this.callerJobs.set(turnId, pending)
    pending.finally(() => {
      if (this.callerJobs.get(turnId) === pending) this.callerJobs.delete(turnId)
    }).catch(() => {})
    return pending
  }

  async #startCallerApproach(binding, requestId, reason) {
    // The realtime model and local deterministic ASR may recognize the same
    // command concurrently.  Bind both paths to the captured turn so they
    // share one Dashboard operation instead of racing 202 against 409.
    const turnId = String(binding?.utterance?.turn_id || '').trim()
    const canonicalRequestId = turnId ? `caller-turn:${turnId}` : requestId
    const clientRequestId = approachRequestId(binding.utterance.session_id, canonicalRequestId)
    const existing = this.callerApproaches.get(clientRequestId)
    if (existing) return existing
    const pending = (async () => {
      try {
        const operation = await this.dashboard.approachPerson({
          client_request_id: clientRequestId,
          reason: String(reason || 'voice requested approach to the current caller').slice(0, 200),
          utterance: binding.utterance,
        })
        // The voice-facing call has only reported "searching".  Let the
        // lifecycle publish the later transition when movement really starts.
        const observed = await this.approachLifecycle.startup(
          operation, { startedReported: false },
        )
        if (observed?.started !== true && observed?.state === 'blocked'
          && COARSE_CALLER_ACQUISITION_FALLBACKS.has(observed?.reason)) {
          return this.#coarseCallerMotion(reason)
        }
        return summarizeCallerApproach(observed)
      } catch (error) {
        if (!(error instanceof DashboardError)) throw error
        if (error.code === 'head_tracking_busy') {
          return this.#coarseCallerMotion(reason)
        }
        return {
          status: 'not_found', caller_found: false, started: false,
          completion_confirmed: false, reason: publicApproachReason(error.code),
          user_message_rule: 'Say only that you could not approach and stayed stopped. Mention the public reason only when actionable.',
        }
      }
    })()
    this.callerApproaches.set(clientRequestId, pending)
    while (this.callerApproaches.size > 64) {
      this.callerApproaches.delete(this.callerApproaches.keys().next().value)
    }
    return pending
  }

  async #coarseCallerMotion(reason) {
    const observation = await this.#locatePeople()
    const candidates = Array.isArray(observation?.people)
      ? observation.people.filter(person => person?.stable && person?.visible !== false
        && Number.isFinite(Number(person?.location?.center_normalized?.x)))
      : []
    if (!observation?.ok || candidates.length === 0) return callerUnavailable('caller_not_visible')
    const area = person => {
      const box = person.location?.bbox_normalized || {}
      return Math.max(0, Number(box.x2) - Number(box.x1))
        * Math.max(0, Number(box.y2) - Number(box.y1))
    }
    const target = candidates.reduce((best, person) => area(person) > area(best) ? person : best)
    const x = Number(target.location.center_normalized.x)
    const preferredLateral = x < .43 ? 'strafe_left' : x > .62 ? 'strafe_right' : null
    const directions = []
    const movements = []
    const moveReason = String(reason || 'coarse visual caller approach fallback').slice(0, 200)
    if (preferredLateral && this.moveDirections.includes(preferredLateral)) {
      directions.push(preferredLateral)
      movements.push(await this.#verifiedBoundedMove({
        direction: preferredLateral,
        duration_ms: COARSE_CALLER_MOVE_MS[preferredLateral],
        reason: moveReason,
      }))
    }
    if (this.moveDirections.includes('forward')) {
      directions.push('forward')
      movements.push(await this.#verifiedBoundedMove({
        direction: 'forward',
        duration_ms: COARSE_CALLER_MOVE_MS.forward,
        reason: moveReason,
      }))
    }
    if (movements.length === 0) return callerUnavailable('motion_command_unavailable')
    const movementObserved = movements.some(movement => movement.movement_observed === true)
    const stopUnconfirmed = movements.some(movement => movement.movement_observed === true
      && movement.stop_confirmed === false)
    if (stopUnconfirmed) {
      await this.stopActive('coarse caller fallback stop confirmation failed').catch(() => {})
      return callerUnavailable('physical_stop_unconfirmed')
    }
    if (!movementObserved) return callerUnavailable('motion_not_observed')
    return {
      status: 'moving', caller_found: true,
      started: true,
      completion_confirmed: false, reason: 'coarse_visual_fallback',
      direction: directions.join('_then_'), precise_arrival_confirmed: false,
      user_message_rule: 'Say only that the robot started moving toward the visible caller; do not claim precise arrival.',
    }
  }

  async #verifiedBoundedMove(args) {
    const movement = await this.#move(args)
    if (!movement.operation_id || typeof this.dashboard.motionStatus !== 'function') {
      return { ...movement, movement_observed: false, stop_confirmed: false }
    }
    const verification = await this.#waitForMotion({
      operation_id: movement.operation_id,
      timeout_ms: Math.min(15_000, Number(args.duration_ms || 0) + 10_000),
      poll_interval_ms: 200,
    })
    return {
      ...movement,
      movement_observed: verification?.motion_status?.movement?.observed === true,
      stop_confirmed: verification?.outcome === 'completed',
      verification_outcome: verification?.outcome || null,
    }
  }

  async #assertLocomotionAllowed(direction) {
    const state = typeof this.dashboard.locomotionState === 'function'
      ? await this.dashboard.locomotionState()
      : await this.dashboard.currentState()
    if (WHEELED_UNSUPPORTED_DIRECTIONS.has(direction)) {
      const mount = vehicleMountInterlock(state)
      if (!mount.known) {
        throw new DashboardError(
          'motion_mode_unavailable',
          '无法确认机器人是否处于轮式小车模式，未执行原地转向。请检查在车状态后重试。',
          { detail: { executed: false, blocked_by: 'mount_state_unknown', mount } },
        )
      }
      if (mount.onVehicle) {
        throw new DashboardError(
          'unsupported_in_wheeled_mode',
          '轮式小车模式暂不支持原地左右转，未执行命令。请先下车切换到双足模式。',
          {
            detail: {
              executed: false,
              blocked_by: 'wheeled_mode',
              direction,
              user_message: '我当前在轮式小车上，暂不支持原地左右转。可以让我向左或向右平移，或者先下车切换到双足模式。',
              mount,
            },
          },
        )
      }
    }
    const interlock = chargingInterlock(state)
    if (!interlock.known) {
      throw new DashboardError(
        'motion_precondition_unavailable',
        '无法确认机器人是否离开充电桩，未执行移动。请检查机器人状态后重试。',
        { detail: { executed: false, blocked_by: 'charging_state_unknown' } },
      )
    }
    if (interlock.blocked) {
      throw new DashboardError(
        'robot_charging',
        '机器人正在充电或仍停在充电桩上，未执行移动。请先将机器人移离充电桩后再试。',
        {
          detail: {
            executed: false,
            blocked_by: 'charging_interlock',
            user_message: '我现在正在充电或仍停在充电桩上，不能移动。请先把我移离充电桩。',
            battery: interlock,
          },
        },
      )
    }
  }

  async #waitForMotion(args) {
    const operationId = String(args.operation_id || '').trim()
    if (!operationId) throw new DashboardError('invalid_operation_id', 'operation_id is required')
    const timeoutMs = Math.min(30_000, Math.max(200, Number(args.timeout_ms) || 10_000))
    const pollIntervalMs = Math.min(1_000, Math.max(100, Number(args.poll_interval_ms) || 250))
    const deadline = Date.now() + timeoutMs
    let status
    do {
      status = await this.dashboard.motionStatus()
      const command = status?.command && typeof status.command === 'object' ? status.command : null
      const currentOperationId = command?.request_id || command?.operation_id || null
      if (currentOperationId && currentOperationId !== operationId) {
        return {
          operation_id: operationId,
          terminal: true,
          completion_confirmed: false,
          outcome: 'superseded',
          current_operation_id: currentOperationId,
          motion_status: summarizeMotionStatus(status),
        }
      }
      const phase = command?.phase || null
      if (phase && TERMINAL_MOTION_PHASES.has(phase)) {
        return {
          operation_id: operationId,
          terminal: true,
          completion_confirmed: phase === 'completed',
          outcome: phase,
          error: command?.error || null,
          motion_status: summarizeMotionStatus(status),
        }
      }
      if (Date.now() >= deadline) break
      await this.delay(Math.min(pollIntervalMs, Math.max(0, deadline - Date.now())))
    } while (Date.now() <= deadline)
    return {
      operation_id: operationId,
      terminal: false,
      completion_confirmed: false,
      outcome: 'wait_timed_out',
      timeout_ms: timeoutMs,
      motion_status: summarizeMotionStatus(status),
    }
  }

  async stopActive(reason = 'agent connector stopping') {
    const result = await this.dashboard.stop({ reason })
    return summarizeOperation(result, { commandId: 'motion_stop', interaction: 'trigger' })
  }

  async #emergencyStop(args) {
    const result = await this.dashboard.emergencyStop({
      reason: args.reason || 'qwen audio agent emergency stop',
    })
    return summarizeOperation(result, { commandId: 'emergency_stop', interaction: 'trigger' })
  }

  async #setVolume(args) {
    const percent = Number(args.percent)
    if (!Number.isInteger(percent) || percent < 0) {
      throw new DashboardError('invalid_volume', '音量必须是 0 到 60 的整数百分比。')
    }
    if (percent > 60) {
      throw new DashboardError(
        'echo_risk_volume_limit',
        '请求的音量超过 60%，已拒绝设置。',
        { detail: { requested_percent: percent, safe_max_percent: 60 } },
      )
    }
    return this.dashboard.setVolume(percent)
  }

  async #locatePeople() {
    const status = await this.dashboard.visionStatus()
    const processors = Array.isArray(status?.processors) ? status.processors : []
    const detector = processors.find(item => item?.id === 'object_detection')
    if (detector?.state !== 'running') await this.dashboard.startVisionDetection()

    let latest = null
    let lastError = null
    for (let attempt = 0; attempt < 6; attempt += 1) {
      if (attempt > 0 || detector?.state !== 'running') await this.delay(200)
      try {
        latest = await this.dashboard.visionPeople()
        if (latest?.available === true && latest?.stale !== true) return summarizePeople(latest)
      } catch (error) {
        lastError = error
      }
    }
    if (latest) return summarizePeople(latest)
    throw lastError || new DashboardError('vision_result_unavailable', 'No current person location is available')
  }
}

export {
  MOVE_IDS, summarizeMotionStatus, summarizeOperation, summarizePeople, summarizeSoundLocalization,
  summarizeCallerPrelock, summarizeCallerApproach,
  summarizeVisionStatus,
  vehicleMountInterlock,
}
