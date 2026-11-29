import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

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
const m1Main = await readFile(join(root, 'examples/m1-robot/main.mjs'), 'utf8')
for (const marker of ['publishApproachEvent:', 'GatewayClientProtocolEvent.CLIENT_EVENT_PUBLISH',
  'robotTools.closeApproachObservation()']) {
  if (!m1Main.includes(marker)) throw new Error(`M1 approach lifecycle is not wired in the release: ${marker}`)
}
const wakeWord = await readFile(join(root, 'examples/m1-robot/wake-word.mjs'), 'utf8')
if (!wakeWord.includes('retained_command_audio_ms: this.ringBytes / 32')
  || !wakeWord.includes("source === 'local_asr' && Number.isFinite(replayMs)")) {
  throw new Error('M1 local wake keyword suppression is not present in the release')
}
const wakeAsr = await readFile(join(root, 'examples/m1-robot/wake_asr.py'), 'utf8')
if (!wakeAsr.includes('def command_tail_ms(text, audio_ms):')
  || !wakeAsr.includes("'replay_ms': elapsed_ms + 200 + tail_ms if tail_ms else 0")) {
  throw new Error('M1 same-utterance wake command retention is not present in the release')
}
const realtimeRuntime = await readFile(join(root, 'server/src/voice/realtime-session-runtime.mjs'), 'utf8')
if (!realtimeRuntime.includes('first local')
  || !realtimeRuntime.includes('keyword does not pay the cold Realtime connection cost')) {
  throw new Error('M1 sleeping Realtime prewarm is not present in the release')
}
console.log(JSON.stringify({ release: manifest.release, commit: manifest.sourceCommit,
  dirty: manifest.sourceDirty, files: manifest.files.length, tree }))
