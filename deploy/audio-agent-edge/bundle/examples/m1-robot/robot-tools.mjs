import { randomUUID } from 'node:crypto'
import { DashboardError, enabledCommands } from './dashboard-client.mjs'
import { M1_EMOTIONS } from './expression-bridge.mjs'
import { ApproachToolContext, approachRequestId } from './approach-context.mjs'
import { ApproachLifecycle, approachEventPayload, approachFailureMessage } from './approach-lifecycle.mjs'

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

const DEDICATED_ACTION_IDS = new Set([
  ...Object.values(MOVE_IDS),
  ...Object.values(VEHICLE_ACTIONS).map(action => action.commandId),
])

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
      stop_confirmation: command.stop_confirmation ?? null,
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

function callerUnavailable(reason = 'current_call_unavailable') {
  return {
    status: 'failed', caller_found: false, started: false,
    completion_confirmed: false, reason,
    failure_reason: reason, failure_message: approachFailureMessage(reason),
    user_message_rule: 'Report only failure_message. Do not invent a cause involving path planning, space or obstacles.',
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
  const terminalFailure = ['blocked', 'failed', 'cancelled', 'stop_unconfirmed'].includes(state)
  const moving = result?.started === true && !arrived && !terminalFailure
  const callerFound = result?.person_observed === true || Boolean(result?.target) || arrived || moving
  const status = arrived ? 'arrived' : terminalFailure
    ? state === 'cancelled' ? 'cancelled' : 'failed'
    : moving ? 'moving' : callerFound ? 'preparing' : 'searching'
  return {
    status,
    caller_found: callerFound,
    started: result?.started === true || arrived,
    completion_confirmed: arrived,
    reason: terminalFailure ? result?.reason : null,
    ...(terminalFailure ? { failure_reason: result?.reason,
      failure_message: approachFailureMessage(result?.reason),
      ...(result.physical_stop_confirmed === true ? { physical_stop_confirmed: true } : {}) } : {}),
    user_message_rule: arrived
      ? 'Say only that you arrived.'
      : moving
        ? 'Say only that you found the user and are coming over.'
        : terminalFailure
          ? 'Report only failure_message. Do not invent a cause involving path planning, space or obstacles.'
          : callerFound ? 'Say that you can see the user and are preparing to move.'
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
    // A voice tool call must acknowledge immediately. Confirming the visible
    // person and preparing the vendor target can take several seconds, so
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
        && !DEDICATED_ACTION_IDS.has(item.id)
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
      tool('m1_get_state', '只读查询机器人整体概览，例如电量、姿态、综合故障或“机器人整体状态怎么样”。不要用于查询某次运动、组合动作、靠近任务、小车/充电桩、视觉目标、声源方向或锁定说话人；这些问题必须使用对应的专用查询工具。绝不把本工具用作动作前置检查。'),
      tool('m1_get_motion_status', '只读查询单次普通移动或单个预编排动作是否开始、正在执行、停止或完成。不要查询组合动作（用 m1_get_sequence_status）、靠近用户任务（用 m1_get_approach_caller_status）或小车/充电桩硬件状态（用 m1_get_vehicle_status）。M1 可处于步态或轮式模式：步态模式下轮速不适用；“遥测未确认”不代表机器人没有移动。'),
      tool('m1_get_vehicle_status', '只读查询是否在轮式小车上、是否在充电桩、车轮里程/电流及小车故障。不要查询普通运动进度、靠近任务，也不要在执行移动前调用；m1_move 和专用小车动作会自行预检查。'),
      tool('m1_get_vision_status', '只读查询视觉服务、目标检测模型和结果流是否正常。用户问“现在看到谁、人在哪里”时不要调用本工具，改用 m1_locate_people。该工具不返回原始图像。'),
      tool('m1_locate_people', '查询当前摄像头画面中是否有人以及人物的二维位置。仅用于“看到人了吗、谁在画面里、人在哪里”；用户询问视觉服务或模型是否正常时改用 m1_get_vision_status。检测未运行时会按需启动。当前不提供真实距离；结果过期、目标丢失或 tentative 时不得声称仍稳定看到人。'),
      tool('m1_locate_sound', '只读查询最近一次可靠声源方向。仅回答“声音从哪边来、声源角度多少”；不查询当前锁定/只听谁（用 m1_get_listening_target），也不识别谁在说话（用 m1_get_speaker），不启动转头或移动。direction_available=true 时可报告机器人水平 360° 内、以自身正前方为 0°、左正右负的连续方位。observation_state=recent 时必须说明数据年龄。quality_score 不是正确概率，也不代表已识别说话人或距离。valid=false 时没有满足年龄限制的可靠方位。', {
        type: 'object',
        properties: {
          max_age_ms: {
            type: 'integer', minimum: 100, maximum: 10_000, default: 2_000,
            description: '可接受的定位结果最大年龄，毫秒。',
          },
        },
        additionalProperties: false,
      }),
      tool('m1_list_actions', '仅在用户询问“你会哪些动作、支持什么动作”时，列出 Dashboard 已启用的机器人动作和交互方式。不要把本工具用作执行动作前的能力检查。'),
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
      definitions.push(
        tool('m1_get_listening_target', '只读查询当前持续生效的“只听/锁定/跟随声音”目标。仅用于“现在只听谁、锁定的是谁、声音目标是谁”。不要用于“我是谁、当前是谁在说话、刚才谁说话”，这些轮次身份问题使用 m1_get_speaker。', noArguments, 'auto', 1),
        tool('m1_set_listening_target', '修改持续生效的统一说话人目标。用户要求“只听小张说话”“锁定小张”“只对小张的声音转头”时用 action=set、display_name=小张；设置后，只有该人的声音能驱动自动转头并进入语音对话，其他声音被静默过滤。用户要求取消锁定或恢复听所有人时用 action=clear。查询当前目标必须使用 m1_get_listening_target；不要用本工具查询，也不要把它用于判断当前是谁在说话。', {
          type: 'object',
          properties: {
            action: { type: 'string', enum: ['set', 'clear'] },
            display_name: { type: 'string', minLength: 1, maxLength: 120, description: 'action=set 时填写指令中只听并面向的已登记档案名。' },
          }, required: ['action'], additionalProperties: false,
        }, 'auto', 1),
        tool('m1_bind_speaker_identity', '仅在说话人本人明确给出名字或称呼时调用，例如“我叫小明”“以后叫我小明”。它把当前轮次的声纹和这个名字绑定；不要因为“记住我的声音、重新录我的声音”调用本工具，那是 m1_manage_speaker(action=enroll)。也不要用于第三人姓名、询问身份或设置只听目标。bound 才表示已持久关联；pending 表示声明已暂存但尚未绑定。', {
          type: 'object',
          properties: {
            display_name: { type: 'string', minLength: 1, maxLength: 120, description: '本人在对应轮次明确给出的姓名或称呼。' },
            turn_id: { type: 'string', minLength: 1, maxLength: 200, description: '可省略，使用当前轮次；指定时必须是这句自我介绍的准确轮次。' },
          }, required: ['display_name'], additionalProperties: false,
        }, 'auto', 1),
        tool('m1_get_speaker', '查询某个语音轮次实际是谁在说话，例如“我是谁、刚才是谁说的、上一句声纹分数多少”。它不查询持续生效的只听/锁定目标；“现在只听谁、锁定谁”必须用 m1_get_listening_target。current 查询当前提问者，previous 查询上一句话，turn_id 精确指定，search 查历史原话，查数数的人时加 subject=counting。追问上次身份查询的分数用 last_query，按返回的 confidence 和 threshold 报告，缺值时说明无可用数值。工具内部已限时等待；pending/unavailable 时不要轮询，verified 才确认姓名。分数是声纹相似度，不是身份正确概率。', {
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
        tool('m1_manage_speaker', '管理声纹音频档案。用户明确说“记住/注册/重新录我的声音”时用 enroll；这会启动多段语音采集，不等同于“我叫小明”，后者使用 m1_bind_speaker_identity。enroll 需提供 display_name，必须等返回 active=true 才说采集已开始，再请用户分几段自然说话，累计约 8～12 秒。采集期间的朗读和数数是样本，不重复注册。等自动完成后才能确认注册成功。cancel_enrollment 取消采集；list 列出档案；delete 删除指定 ID。不要用本工具设置只听目标或查询当前说话人。', {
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
        tool('m1_execute_action', `${ACTION_ACK}仅执行一个非移动、非小车、非靠近的预编排动作，例如挥手、点头或手臂复位。方向移动必须用 m1_move；靠近用户必须用 m1_approach_caller；上下小车、回充和驶离充电桩必须用对应专用工具。若同一句话要求两个或更多动作按顺序执行，必须只调用一次 m1_execute_sequence。工具返回 completion_confirmed=false 时不能声称完成，是否开始以实际观测为准。`, actionSchema))
      definitions.splice(4, 0,
        tool('m1_execute_sequence', `${ACTION_ACK}用户在同一句话中要求两个或更多动作按“先、再、然后、最后”或给定列表顺序执行时，必须只调用一次本工具，按原顺序填写 steps；禁止拆成多个 m1_execute_action 或 m1_move，也禁止并行调用。支持两个到八个已启用动作，并支持 move_forward、move_backward、strafe_left、strafe_right 等有限时长移动步骤。只有前一步确认完成才启动下一步；任一步失败就终止剩余动作；用户要求停止时取消当前及剩余步骤。例如“先前进，再后退”应提交 move_forward、move_backward 两步；“先挥手，再把手臂复位”应提交 wave_hand、hand_reset 两步。序列受理后不要再调用任何动作工具补做步骤。`, sequenceSchema, 'none', 1))
    }
    if (this.moveDirections.length) {
      definitions.splice(this.safeActionIds.length ? 4 : 3, 0,
        tool('m1_move', `${ACTION_ACK}用于有限时长的前进、后退、横移和转向。返回 robot_charging 时说明移动未执行，需先离桩。用户明确要求前进或后退多少米时填写 distance_m，Dashboard 按左右轮累计里程增量闭环停止；当前计数到米的比例仍待实车标定。横移不支持 distance_m，继续按 duration_ms 限时停止。厂商受理后立即返回；受理不代表已观测到运动或完成。步态模式下轮速为 0 不是失败。`, {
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
        tool('m1_approach_caller', `${ACTION_ACK}用户说“过来”“靠近我”“到我这里来”或明确同义表达时直接调用。接单最多简短回应一次，中途仅在被问时报告进度。收到最终播报指令时照给出的结果句说一次。实验室场景为前半球内一名静止呼叫者。由厂家视觉提供目标，FullPlan 负责跟踪、规划和到达判断。绝不静默退回固定向前。searching 表示正在确认目标，preparing 表示已看到人、正在准备。只有 moving 表示已观测到移动，arrived 且确认完成才能说已到达。失败时只说明 failure_message 给出的原因，缺少具体原因就明确说尚未确认；禁止猜测路径规划失败、空间不足或障碍物。`, {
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
    definitions.push(tool('m1_get_sequence_status', '只读查询由 m1_execute_sequence 启动的组合动作状态。普通单次移动或动作使用 m1_get_motion_status；靠近用户使用 m1_get_approach_caller_status。只有 completion_confirmed=true 才能说整组动作已完成。', {
      type: 'object', properties: { sequence_id: { type: 'string', minLength: 1 } }, additionalProperties: false,
    }))
    definitions.push(tool('m1_get_approach_caller_status', '只读查询由 m1_approach_caller 启动的靠近呼叫者任务。不要用它查询普通移动、单个动作或组合动作。只在 outcome 确认到达时说明已到达；blocked、needs_target、失败或取消均不能当作到达。', {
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
      else if (['m1_get_approach_caller_status', 'm1_get_approach_status'].includes(name)) output = summarizeCallerApproach(
        await this.dashboard.approachStatus(args.operation_id))
      else if (name === 'm1_locate_sound') output = summarizeSoundLocalization(
        await this.dashboard.soundLocalization(),
        { maxAgeMs: Math.min(10_000, Math.max(100, Number(args.max_age_ms) || 2_000)) },
      )
      else if (name === 'm1_get_speaker' && this.speakers) output = await (this.speakers.querySpeakerWhenReady?.(args) ?? this.speakers.querySpeaker(args))
      else if (name === 'm1_get_listening_target' && this.speakers) output = await this.#getListeningTarget()
      else if (['m1_set_listening_target', 'm1_set_sound_gaze_target'].includes(name) && this.speakers) output = await this.#setSoundGazeTarget(args)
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
    if (!context) return callerUnavailable()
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
    const event = approachEventPayload({ ...result, state: result?.status, person_observed: result?.caller_found,
      operation_id: `caller-${turnId}` })
    if (event) await this.publishApproachEvent(event)
  }

  async approachCallerForTurn({ turnId, reason } = {}) {
    const trustedTurnId = String(turnId || '').trim()
    if (!trustedTurnId) {
      return callerUnavailable()
    }
    return this.#callerJob({ turnId: trustedTurnId, reason })
  }

  approachVisibleCaller({ reason } = {}) {
    if (this.localApproachJob) return this.localApproachJob
    const pending = (async () => {
      const moveReason = reason || 'local explicit approach command for the single visible caller'
      const turnId = this.approachContext.turnId
      if (this.approachContext.currentViewUtterance(turnId, this.speakers?.turnStore?.sessionId)) {
        return this.#callerJob({ turnId, reason: moveReason })
      }
      const localTurnId = randomUUID()
      const utterance = { session_id: 'local-approach', turn_id: localTurnId, selection_mode: 'current_view' }
      const result = await this.#startCallerApproach({ utterance }, localTurnId, moveReason)
      await this.#publishCallerTerminal(result, localTurnId).catch(() => {})
      return result
    })().finally(() => {
      if (this.localApproachJob === pending) this.localApproachJob = null
    })
    this.localApproachJob = pending
    return pending
  }

  #callerJob({ turnId, reason, isCurrent = null }) {
    const existing = this.callerJobs.get(turnId)
    if (existing) return existing
    const pending = (async () => {
      const utterance = this.approachContext.currentViewUtterance(turnId, this.speakers?.turnStore?.sessionId)
      if (!utterance) return callerUnavailable()
      if (isCurrent && !isCurrent()) return callerUnavailable()
      return this.#startCallerApproach({ utterance }, `caller-turn:${turnId}`, reason)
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
        const observed = await this.approachLifecycle.startup(operation)
        return summarizeCallerApproach(observed)
      } catch (error) {
        if (!(error instanceof DashboardError)) throw error
        return callerUnavailable(error.code)
      }
    })()
    this.callerApproaches.set(clientRequestId, pending)
    while (this.callerApproaches.size > 64) {
      this.callerApproaches.delete(this.callerApproaches.keys().next().value)
    }
    return pending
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

  async #getListeningTarget() {
    const result = await this.dashboard.getListeningTarget()
    const speakerId = typeof result?.speaker_id === 'string' && result.speaker_id.trim()
      ? result.speaker_id.trim() : null
    const enabled = result?.conversation_filter_enabled === true
    const profiles = Array.isArray(result?.profiles) ? result.profiles : []
    const profile = profiles.find(item => item?.speaker_id === speakerId)
    if (result?.profiles_available === false) {
      return {
        status: 'unavailable', speaker_id: speakerId, display_name: null,
        conversation_filter_enabled: null,
        user_message_rule: '只说明当前无法确认锁定目标，不要猜测姓名，也不要改查当前说话人。',
      }
    }
    if (enabled && speakerId) {
      return {
        status: 'selected', speaker_id: speakerId,
        display_name: profile?.display_name ?? null,
        conversation_filter_enabled: true,
        user_message_rule: profile?.display_name
          ? `只说明当前只听并面向「${profile.display_name}」。`
          : '说明已启用说话人锁定，但当前读不到这个档案的显示名。',
      }
    }
    if (!enabled && !speakerId) {
      return {
        status: 'cleared', speaker_id: null, display_name: null,
        conversation_filter_enabled: false,
        user_message_rule: '只说明当前没有锁定说话人，所有人的有效语音都可进入对话。',
      }
    }
    return {
      status: 'inconsistent', speaker_id: speakerId,
      display_name: profile?.display_name ?? null,
      conversation_filter_enabled: enabled,
      user_message_rule: '说明锁定状态不一致，当前无法确认只听谁；不要猜测，也不要改查当前说话人。',
    }
  }

  async #setSoundGazeTarget({ action, display_name }) {
    let target = null
    if (action === 'set') {
      const name = typeof display_name === 'string' ? display_name.normalize('NFKC').trim() : ''
      if (!name || name.length > 120) {
        throw new DashboardError('speaker_name_required', '要只听并面向谁？')
      }
      const { items } = await this.speakers.list()
      const matches = (items || []).filter(profile => profile.speaker_id &&
        profile.display_name?.normalize('NFKC').trim().toLowerCase() === name.toLowerCase())
      if (!matches.length) {
        throw new DashboardError('speaker_not_found', `声纹库里没有叫「${name}」的档案。`)
      }
      if (matches.length > 1) {
        throw new DashboardError('ambiguous_speaker_name', `声纹库里有多个叫「${name}」的档案，请在 Dashboard 里选择。`)
      }
      target = matches[0]
    } else if (action !== 'clear') {
      throw new DashboardError('invalid_sound_gaze_action', '请指定要设置或清空统一说话人目标。')
    }
    const speaker_id = target?.speaker_id ?? null
    const result = await this.dashboard.setSoundGazeTarget(speaker_id)
    if (result?.speaker_id !== speaker_id
      || result?.conversation_filter_enabled !== Boolean(target)) {
      throw new DashboardError('sound_gaze_target_unconfirmed', '转头和对话的统一说话人目标未确认保存。')
    }
    return { status: target ? 'selected' : 'cleared', speaker_id,
      display_name: target?.display_name ?? null,
      conversation_filter_enabled: Boolean(target),
      user_message_rule: target
        ? '确认现在只听并面向这个说话人；其他人的语音不会进入对话。'
        : '确认已清空目标，恢复听所有人并按任意有效声源转头。' }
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
