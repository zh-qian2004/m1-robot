#!/usr/bin/env node
import { WebSocket } from 'ws'
import { join } from 'node:path'
import { GatewayClient } from '../../shared/gateway/client-sdk.mjs'
import {
  GatewayClientCapability,
} from '../../shared/protocol/gateway-client-protocol.mjs'
import { createLogger } from '../../shared/logger.mjs'
import { resolveRuntimePaths } from '../../shared/runtime-paths.mjs'
import { loadM1Config } from './config.mjs'
import { DashboardClient } from './dashboard-client.mjs'
import { M1RobotTools } from './robot-tools.mjs'
import { M1TextDisplay } from './text-display.mjs'
import {
  AudioInputForwarder, AudioOutputBridge, M1AudioBridge, RemoteClockEstimator,
} from './audio-service-bridge.mjs'
import { WakeDialogueInputSwitch } from './audio-service-bridge.mjs'
import { AgentStatusReporter } from './agent-status-reporter.mjs'
import { SpeakerIdentityBridge } from './speaker-identity.mjs'
import { VendorEventForwarder } from './vendor-event-bridge.mjs'
import { acquireM1ConnectorInstance } from './instance-lock.mjs'
import { ExpressionBridge } from './expression-bridge.mjs'
import { M1WakeWord } from './wake-word.mjs'

const config = loadM1Config()
const instanceLock = acquireM1ConnectorInstance(
  resolveRuntimePaths().stateDirectory,
  config.clientInstanceId,
)
process.once('exit', () => instanceLock.release())
const latencyLogger = createLogger({
  component: 'm1-connector',
  fileName: 'm1-connector.log',
  consoleEnabled: false,
})
const logTelemetry = ({ event, ...fields }) => latencyLogger.info(event || 'audio.latency', fields)
const robotClock = new RemoteClockEstimator()
const dashboard = new DashboardClient({
  baseUrl: config.dashboardUrl,
  timeoutMs: config.dashboardTimeoutMs,
})
let gateway
let inputSwitch
const expressions = new ExpressionBridge({
  dashboard: { expression: payload => fetch(
    `${process.env.M1_EXPRESSION_ORIGIN || (config.deploymentMode === "edge" ? "http://127.0.0.1:8092" : config.dashboardUrl)}/api/expression`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify(payload), signal: AbortSignal.timeout(500),
    }).then(async response => {
      if (!response.ok) throw new Error(`Expression HTTP ${response.status}`)
      return response.json()
    }) },
  onStatus: status => logStatus(status),
})
const speakers = new SpeakerIdentityBridge({
  baseUrl: config.speakerServiceOrigin,
  eventUrl: config.speakerEventUrl,
  WebSocketImpl: WebSocket,
  fetchImpl: globalThis.fetch,
  timeoutMs: config.speakerRequestTimeoutMs,
  maxIdentityAgeMs: config.speakerIdentityMaxAgeMs,
  reconnectMinMs: config.reconnectMinMs,
  reconnectMaxMs: config.reconnectMaxMs,
  turnStorePath: join(resolveRuntimePaths().stateDirectory, 'm1-speaker-turns.json'),
  sessionId: new URL(config.gatewayUrl).searchParams.get('sessionId') || 'main',
  onStatus: status => logStatus(status),
})
const textDisplay = new M1TextDisplay()
textDisplay.start()
  .then(() => console.info('[m1] text_display ready'))
  .catch(error => console.warn(`[m1] text_display unavailable: ${error.message}`))
const robotTools = new M1RobotTools({ dashboard, speakers, textDisplay })

try {
  await robotTools.initialize()
  console.info(`[m1] loaded ${robotTools.commands.length} enabled Dashboard commands`)
} catch (error) {
  console.warn(`[m1] Dashboard capability discovery failed; control actions start unavailable: ${error.message}`)
}

let shuttingDown = false
const componentStatus = {
  gateway: { state: 'starting' },
  audio_input: { state: 'starting' },
  audio_output: { state: 'idle' },
  speaker_identity: { state: 'starting' },
  vendor_events: { state: 'starting' },
}
const logStatus = status => {
  const error = status.error?.message || status.error?.code || status.error
  const component = status.component || 'gateway'
  componentStatus[component] = {
    state: status.state || 'unknown',
    ...(status.keyword ? { keyword: status.keyword } : {}),
    updated_at: Date.now() / 1_000,
    ...(status.responseId ? { response_id: status.responseId } : {}),
    ...(error ? { error: String(error) } : {}),
  }
  console.info(`[m1] ${status.component || 'gateway'} ${status.state}${error ? `: ${error}` : ''}`)
}

const wakeWord = new M1WakeWord({
  onSleep: () => { expressions.setSleeping(true); output.cancel('voice_sleep') },
  onWake: () => expressions.setSleeping(false),
  python: config.wakeWordPython,
  asrModelRoot: config.wakeWordAsrModelRoot,
  enabled: config.wakeWordEnabled,
  modelRoot: config.wakeWordModelRoot || join(resolveRuntimePaths().cacheDirectory, 'models/wake-word'),
  idleMs: config.wakeWordIdleMs,
  threshold: config.wakeWordThreshold,
  sendGateway: event => gateway?.send(event) === true,
  onStatus: logStatus,
  onTelemetry: logTelemetry,
})

const dialogueInput = new AudioInputForwarder({
  url: config.audioInputUrl,
  WebSocketImpl: WebSocket,
  sendGateway: event => gateway?.send(event) === true,
  gatewayState: () => ({ ready: gateway?.ready === true, bufferedAmount: gateway?.bufferedAmount || 0 }),
  onStatus: logStatus,
  onTelemetry: logTelemetry,
  clockEstimator: robotClock,
  reconnectMinMs: config.reconnectMinMs,
  reconnectMaxMs: config.reconnectMaxMs,
  maxGatewayBufferedBytes: config.maxGatewayBufferedBytes,
})

const wakeInputUrl = new URL(config.audioInputUrl)
wakeInputUrl.searchParams.set('speaker_filter', 'raw')
const wakeInput = new AudioInputForwarder({
  url: wakeInputUrl.toString(),
  WebSocketImpl: WebSocket,
  sendGateway: event => gateway?.send(event) === true,
  gatewayState: () => ({ ready: gateway?.ready === true, bufferedAmount: gateway?.bufferedAmount || 0 }),
  onStatus: logStatus,
  onTelemetry: logTelemetry,
  // The raw stream is local KWS input only. Its forward callback is
  // intentionally empty, so unverified audio can never reach the dialogue.
  onPcm: pcm => wakeWord.accept(pcm, () => {}),
  clockEstimator: robotClock,
  reconnectMinMs: config.reconnectMinMs,
  reconnectMaxMs: config.reconnectMaxMs,
  maxGatewayBufferedBytes: config.maxGatewayBufferedBytes,
})
inputSwitch = new WakeDialogueInputSwitch({
  wakeInput,
  dialogueInput,
  awake: !config.wakeWordEnabled,
})

let audioBridge
const output = new AudioOutputBridge({
  url: config.audioOutputUrl,
  cancelUrl: config.audioOutputCancelUrl,
  WebSocketImpl: WebSocket,
  fetchImpl: globalThis.fetch,
  sendGateway: event => gateway?.send(event) === true,
  onPlayback: (active, record) => {
    wakeWord.playback(active)
    audioBridge?.setPlaybackActive(active)
    expressions.setPlayback(active, record)
  },
  onStatus: logStatus,
  onTelemetry: logTelemetry,
  clockEstimator: robotClock,
  maxBufferedBytes: config.maxOutputBufferedBytes,
  cancelTimeoutMs: config.outputCancelTimeoutMs,
})
audioBridge = new M1AudioBridge({ input: inputSwitch, output, halfDuplex: config.halfDuplex })

gateway = new GatewayClient({
  url: config.gatewayUrl,
  createSocket: (url, options) => new WebSocket(url, options),
  clientType: 'm1-robot',
  clientVersion: '1.1.0',
  clientInstanceId: config.clientInstanceId,
  clientLabel: config.clientLabel,
  accessToken: config.gatewayAccessToken,
  capabilities: [
    ...(config.wakeWordEnabled ? [GatewayClientCapability.CLIENT_PRESENCE,
      GatewayClientCapability.CLIENT_ACTION_ENTER_SLEEP] : []),
    GatewayClientCapability.INPUT_AUDIO,
    GatewayClientCapability.PLAYBACK_RECEIPTS,
    GatewayClientCapability.SESSION_HEARTBEAT,
    GatewayClientCapability.CLIENT_EVENTS,
  ],
  tools: [...wakeWord.definitions(), ...robotTools.definitions()],
  locale: config.locale,
  timeZone: config.timeZone,
  configure: () => ({
    wakeWordOnly: config.wakeWordEnabled,
    voiceEnabled: true,
    inputEnabled: true,
    outputEnabled: true,
    textOnly: false,
  }),
  reconnectMinMs: config.reconnectMinMs,
  reconnectMaxMs: config.reconnectMaxMs,
  onEvent: (event, metadata) => {
    robotTools.observeGatewayEvent(event, metadata)
    wakeWord.observe(event)
    speakers.observeGatewayEvent(event)
    audioBridge.handleGateway(event)
    expressions.observeGateway(event)
  },
  onAction: event => wakeWord.handleAction(event) || robotTools.handle(event),
  onStatus: status => {
    wakeWord.connection(status.state)
    logStatus(status)
    if (status.state === 'ready') expressions.ready()
    if (['disconnected', 'unavailable', 'occupied', 'replaced', 'revoked'].includes(status.state)) {
      robotTools.resetActionContext()
      output.cancel(`gateway_${status.state}`)
      expressions.disconnected()
      robotTools.stopActive(`Gateway ${status.state}`).catch(error => {
        console.warn(`[m1] fail-safe stop failed: ${error.message}`)
      })
    }
  },
})

const vendorEvents = new VendorEventForwarder({
  url: config.vendorEventUrl,
  WebSocketImpl: WebSocket,
  gateway,
  instanceId: config.clientInstanceId,
  gatewayState: () => ({ ready: gateway?.ready === true }),
  onStatus: logStatus,
  reconnectMinMs: config.reconnectMinMs,
  reconnectMaxMs: config.reconnectMaxMs,
  heartbeatMs: config.vendorEventHeartbeatMs,
})

const statusReporter = new AgentStatusReporter({
  dashboard,
  healthUrl: config.gatewayHealthUrl,
  accessToken: config.gatewayAccessToken,
  instanceId: config.clientInstanceId,
  label: config.clientLabel,
  deploymentMode: config.deploymentMode,
  intervalMs: config.agentStatusIntervalMs,
  connectorStatus: () => structuredClone(componentStatus),
  onStatus: logStatus,
})

expressions.start()
wakeWord.start()
audioBridge.start()
gateway.start()
speakers.start()
vendorEvents.start()
statusReporter.start()

async function close(signal) {
  if (shuttingDown) return
  shuttingDown = true
  console.info(`[m1] shutting down on ${signal}`)
  statusReporter.stop()
  vendorEvents.stop()
  speakers.stop()
  expressions.stop()
  wakeWord.stop()
  audioBridge.stop()
  gateway.stop()
  textDisplay.close()
  try { await robotTools.stopActive(`M1 connector shutdown: ${signal}`) }
  catch (error) { console.warn(`[m1] shutdown stop failed: ${error.message}`) }
  try { await latencyLogger.flush() }
  finally { instanceLock.release() }
}

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.once(signal, async () => {
    await close(signal)
    process.exit(0)
  })
}
