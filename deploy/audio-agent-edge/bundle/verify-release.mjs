import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const root = process.argv[2] || process.cwd()
const manifest = JSON.parse(await readFile(join(root, 'release-manifest.json'), 'utf8'))
if (manifest.schema !== 'm1-edge-release/v1' || !Array.isArray(manifest.files)) {
  throw new Error('Invalid release manifest')
}
const lines = []
for (const file of manifest.files) {
  if (!/^[A-Za-z0-9._/-]+$/.test(file.path) || file.path.includes('..')) {
    throw new Error(`Invalid release path: ${file.path}`)
  }
  const digest = createHash('sha256').update(await readFile(join(root, file.path))).digest('hex')
  if (digest !== file.sha256) throw new Error(`Release file mismatch: ${file.path}`)
  lines.push(`${digest} ${file.path}\n`)
}
const tree = createHash('sha256').update(lines.join('')).digest('hex')
if (tree !== manifest.sourceTreeSha256) throw new Error('Release tree mismatch')
const files = new Set(manifest.files.map(file => file.path))
const readReleaseFile = async path => {
  if (!files.has(path)) throw new Error(`Required release file is not checksummed: ${path}`)
  return readFile(join(root, path), 'utf8')
}
const m1Main = await readReleaseFile('examples/m1-robot/main.mjs')
for (const marker of ['publishApproachEvent:', 'GatewayClientProtocolEvent.CLIENT_EVENT_PUBLISH',
  'robotTools.closeApproachObservation()', 'robotTools.observeGatewayEvent(event, metadata)',
  'speakers.observeGatewayEvent(event)', 'approachIntent.observe(event, metadata)',
  'approachIntent.close()', 'robotTools.resetActionContext()',
  "void output.preconnect('wake')", "output.releasePreconnect('sleep')",
  'expressions.observeComponentStatus(status)',
  'python: config.wakeWordPython', 'enabled: config.wakeWordEnabled']) {
  if (!m1Main.includes(marker)) throw new Error(`M1 approach lifecycle is not wired in the release: ${marker}`)
}
const approachIntent = await readReleaseFile('examples/m1-robot/approach-intent.mjs')
const audioBridge = await readReleaseFile('examples/m1-robot/audio-service-bridge.mjs')
const expressionBridge = await readReleaseFile('examples/m1-robot/expression-bridge.mjs')
if (!expressionBridge.includes('observeComponentStatus(status = {})')
  || !expressionBridge.includes('minimumMs: 1_000')) {
  throw new Error('M1 loading expression is not present in the release')
}
if (!audioBridge.includes("preconnect(reason = 'wake')")
  || !audioBridge.includes("socket.send(JSON.stringify({ type: 'output_prepare', reason }))")
  || !audioBridge.includes('releasePreconnect(reason = \'sleep\')')
  || !audioBridge.includes("void this.preconnect('next_response')")
  || !audioBridge.includes('onPcm = null')) {
  throw new Error('M1 output preconnect and KWS audio feed are not present in the release')
}
if (!m1Main.includes("wakeInputUrl.searchParams.set('speaker_filter', 'raw')")
  || !m1Main.includes('new WakeDialogueInputSwitch({')
  || !m1Main.includes('onPcm: pcm => wakeWord.accept(pcm, () => {})')
  || !audioBridge.includes('export class WakeDialogueInputSwitch')) {
  throw new Error('M1 wake detector must run outside the selected-speaker dialogue gate')
}
if (!approachIntent.includes('approachCallerForTurn')
  || !approachIntent.includes('isExplicitApproachIntent')) {
  throw new Error('Deterministic caller-approach intent fallback is not present in the release')
}
const actionSpeechConstraint = '立即调用动作工具。当动作需要明显等待时，可用自然且极短的表达告知用户。'
const robotTools = await readReleaseFile('examples/m1-robot/robot-tools.mjs')
const assistantProfile = await readReleaseFile('examples/m1-robot/profile/ASSISTANT.md')
const robotRules = await readReleaseFile('examples/m1-robot/profile/ROBOT.md')
if (!assistantProfile.includes('小麦') || [...assistantProfile.trim()].length > 4000
  || /\bm1_\w+|spawn_thinking/.test(assistantProfile)) {
  throw new Error('M1 persona must fit the default profile limit and exclude tool routing')
}
for (const name of ['m1_stop', 'm1_emergency_stop', 'm1_approach_caller', 'cancel_agent_task']) {
  if (!robotRules.includes(name)) throw new Error(`Missing M1 routing rule for ${name}`)
}
if (!robotTools.includes("tool('m1_execute_sequence'")
  || !robotTools.includes("name === 'm1_execute_sequence'")
  || !robotTools.includes('禁止拆成多个 m1_execute_action')
  || !robotTools.includes('move_forward、move_backward')
  || !robotTools.includes("sequenceSchema, 'none'")
  || !robotTools.includes('Number(args.duration_ms) || this.maxMoveMs')) {
  throw new Error('M1 serial action sequence tool is not present in the release')
}
if (!robotTools.includes(actionSpeechConstraint)
  || robotTools.includes('好，我现在执行') || robotRules.includes('好，我先找一下你')) {
  throw new Error('M1 actions must use the non-scripted speech constraint')
}
const wakeWord = await readReleaseFile('examples/m1-robot/wake-word.mjs')
if (!wakeWord.includes('retained_command_audio_ms: this.ringBytes / 32')
  || !wakeWord.includes("source === 'local_asr' && Number.isFinite(replayMs)")) {
  throw new Error('M1 local wake keyword suppression is not present in the release')
}
if (!wakeWord.includes("'n ǐ h ǎo x iǎo m ài @你好小麦'")
  || wakeWord.includes('@你好M1')) {
  throw new Error('Edge release must use the 你好小麦 wake phrase')
}
const wakeAsr = await readReleaseFile('examples/m1-robot/wake_asr.py')
if (!wakeAsr.includes('def command_tail_ms(text, audio_ms):')
  || !wakeAsr.includes("'replay_ms': elapsed_ms + 200 + tail_ms if tail_ms else 0")) {
  throw new Error('M1 same-utterance wake command retention is not present in the release')
}
if (!wakeAsr.includes("WAKE_PHRASE = re.compile(r'你好小麦')")
  || wakeAsr.includes('你好(?:m')) {
  throw new Error('Local wake ASR must use the 你好小麦 phrase')
}
const realtimeRuntime = await readReleaseFile('server/src/voice/realtime-session-runtime.mjs')
if (!realtimeRuntime.includes('first local')
  || !realtimeRuntime.includes('keyword does not pay the cold Realtime connection cost')) {
  throw new Error('M1 sleeping Realtime prewarm is not present in the release')
}

// Resolve the packaged configuration through the packaged loader and construct
// its wake controller without starting it. This catches a config rollback that
// silently selects the wrong runtime; no worker, model download or audio runs.
const edgeConfig = JSON.parse(await readReleaseFile('examples/m1-robot/m1-robot.config.edge.json'))
await readReleaseFile('examples/m1-robot/config.mjs')
await readReleaseFile('examples/m1-robot/native-wake-word.mjs')
await readReleaseFile('examples/m1-robot/native-wake-word.py')
const moduleUrl = name => pathToFileURL(join(root, 'examples/m1-robot', name)).href
const { loadM1Config } = await import(moduleUrl('config.mjs'))
const config = loadM1Config(edgeConfig.connector?.environment || {})
if (!config.wakeWordEnabled || !config.wakeWordPython) {
  throw new Error('Edge release must enable the configured native wake runtime')
}
if (config.wakeWordAsrModelRoot) {
  throw new Error('Edge release must not enable the SenseVoice wake ASR fallback')
}
const packageJson = JSON.parse(await readReleaseFile('package.json'))
const packageLock = JSON.parse(await readReleaseFile('package-lock.json'))
const sherpaDependency = packageJson.dependencies?.['sherpa-onnx']
if (!sherpaDependency || packageLock.packages?.['']?.dependencies?.['sherpa-onnx'] !== sherpaDependency
  || !packageLock.packages?.['node_modules/sherpa-onnx']?.version) {
  throw new Error('Wake model support requires sherpa-onnx in both package.json and package-lock.json')
}
const { M1WakeWord } = await import(moduleUrl('wake-word.mjs'))
const { NativeWakeWordRuntime } = await import(moduleUrl('native-wake-word.mjs'))
const wake = new M1WakeWord({ enabled: config.wakeWordEnabled, python: config.wakeWordPython,
  asrModelRoot: config.wakeWordAsrModelRoot, modelRoot: config.wakeWordModelRoot,
  threshold: config.wakeWordThreshold, idleMs: config.wakeWordIdleMs, sendGateway: () => false })
if (!(wake.runtime instanceof NativeWakeWordRuntime)) {
  throw new Error('Packaged wake configuration did not select NativeWakeWordRuntime')
}
console.log(JSON.stringify({ release: manifest.release, commit: manifest.sourceCommit,
  dirty: manifest.sourceDirty, files: manifest.files.length, tree,
  wake: { enabled: wake.enabled, runtime: wake.runtime.constructor.name,
    asrConfigured: false, workerStarted: false } }))
