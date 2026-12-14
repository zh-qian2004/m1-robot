import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import test from 'node:test'

import {
  AudioInputForwarder, AudioOutputBridge, M1AudioBridge, WakeDialogueInputSwitch,
} from '../bundle/examples/m1-robot/audio-service-bridge.mjs'

class FakeSocket extends EventEmitter {
  static instances = []

  constructor(url) {
    super()
    this.url = url
    this.readyState = 0
    this.bufferedAmount = 0
    this.sent = []
    FakeSocket.instances.push(this)
    queueMicrotask(() => {
      this.readyState = 1
      this.emit('open')
    })
  }

  send(value) { this.sent.push(value) }

  close() {
    if (this.readyState === 3) return
    this.readyState = 3
    queueMicrotask(() => this.emit('close'))
  }
}

function messageTypes(socket) {
  return socket.sent
    .filter(value => typeof value === 'string')
    .map(value => JSON.parse(value).type)
}

test('input backlog reports correlate both sides and retain preceding receive counts', async () => {
  const telemetry = []
  const input = new AudioInputForwarder({
    url: 'ws://audio.test/ws/audio/input',
    WebSocketImpl: FakeSocket,
    sendGateway: () => true,
    gatewayState: () => ({ ready: true, bufferedAmount: 0 }),
    onTelemetry: event => telemetry.push(event),
  })
  input.start()
  try {
    await new Promise(resolve => setImmediate(resolve))
    const socket = FakeSocket.instances.at(-1)
    const control = event => socket.emit('message', Buffer.from(JSON.stringify(event)), false)
    control({ type: 'audio_start', encoding: 'pcm_16000_16_1', sample_rate: 16000, channels: 1 })
    socket.emit('message', Buffer.alloc(640), true)
    control({ type: 'audio_stats', sent_frames: 1, dropped_frames: 0, queue_depth: 0,
      server_sent_at_ms: Date.now(), capture_to_robot_send_ms: 20 })
    assert.equal(telemetry.filter(event => event.event === 'audio.input_backlog').length, 0)
    control({ type: 'audio_stats', sent_frames: 1, dropped_frames: 3, queue_depth: 50,
      server_sent_at_ms: Date.now(), capture_to_robot_send_ms: 1000, backlog_id: 'stream:123' })
    await new Promise(resolve => setImmediate(resolve))
    const backlog = telemetry.find(event => event.event === 'audio.input_backlog')
    assert.equal(backlog.backlog_id, 'stream:123')
    assert.deepEqual(backlog.windows.map(window => window.pcm_frames), [1, 0])
    assert.equal(backlog.windows.at(-1).server_dropped_frames, 3)
  } finally {
    input.stop()
  }
})

function makeOutput(statuses = []) {
  FakeSocket.instances = []
  return new AudioOutputBridge({
    url: 'ws://audio.test/ws/audio/output',
    WebSocketImpl: FakeSocket,
    sendGateway: () => true,
    onStatus: status => statuses.push(status),
  })
}

test('wake detector and selected dialogue use mutually exclusive input streams', () => {
  const calls = []
  const fakeInput = name => ({
    start: () => calls.push(`${name}:start`),
    stop: () => calls.push(`${name}:stop`),
    setSuppressed: value => calls.push(`${name}:suppressed:${value}`),
  })
  const input = new WakeDialogueInputSwitch({
    wakeInput: fakeInput('wake-raw'),
    dialogueInput: fakeInput('dialogue-selected'),
  })

  input.start()
  input.setAwake(true)
  input.setAwake(false)
  input.stop()

  assert.deepEqual(calls, [
    'dialogue-selected:stop', 'wake-raw:suppressed:false', 'wake-raw:start',
    'wake-raw:stop', 'dialogue-selected:suppressed:false', 'dialogue-selected:start',
    'dialogue-selected:stop', 'wake-raw:suppressed:false', 'wake-raw:start',
    'wake-raw:stop', 'dialogue-selected:stop',
  ])
})

test('awake preconnects once and the first response reuses the prepared socket', async () => {
  const statuses = []
  const output = makeOutput(statuses)
  const input = { start() {}, stop() {}, setSuppressed() {} }
  const bridge = new M1AudioBridge({ input, output })

  bridge.handleGateway({ type: 'voice.sleep', state: 'awake' })
  bridge.handleGateway({ type: 'voice.sleep', state: 'awake' })
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(FakeSocket.instances.length, 1)
  const socket = FakeSocket.instances[0]
  assert.deepEqual(messageTypes(socket), ['output_prepare'])

  socket.emit('message', Buffer.from(JSON.stringify({ type: 'output_prepared' })), false)
  assert.equal(statuses.at(-1).state, 'preconnected')

  bridge.handleGateway({
    type: 'audio.delta', responseId: 'response-1', sampleRate: 24_000,
    audio: Buffer.from([1, 2, 3, 4]).toString('base64'),
  })
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(FakeSocket.instances.length, 1)
  assert.deepEqual(messageTypes(socket), ['output_prepare', 'audio_start'])
  output.stop()
})

test('sleep releases an unused preconnected socket', async () => {
  const output = makeOutput()
  const input = { start() {}, stop() {}, setSuppressed() {} }
  const bridge = new M1AudioBridge({ input, output })

  bridge.handleGateway({ type: 'voice.sleep', state: 'awake' })
  await new Promise(resolve => setImmediate(resolve))
  const socket = FakeSocket.instances[0]
  socket.emit('message', Buffer.from(JSON.stringify({ type: 'output_prepared' })), false)

  bridge.handleGateway({ type: 'voice.sleep', state: 'sleeping' })
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(socket.readyState, 3)
  output.stop()
})

test('the next response uses a socket prepared after the previous playback', async () => {
  const statuses = []
  const output = makeOutput(statuses)
  const bridge = new M1AudioBridge({ input: { start() {}, stop() {}, setSuppressed() {} }, output })

  bridge.handleGateway({ type: 'voice.sleep', state: 'awake' })
  await new Promise(resolve => setImmediate(resolve))
  const first = FakeSocket.instances[0]
  first.emit('message', Buffer.from(JSON.stringify({ type: 'output_prepared' })), false)
  bridge.handleGateway({ type: 'audio.delta', responseId: 'first', sampleRate: 24_000,
    audio: Buffer.from([1, 2]).toString('base64') })
  await new Promise(resolve => setImmediate(resolve))
  first.emit('message', Buffer.from(JSON.stringify({ type: 'output_ready', response_id: 'first' })), false)
  bridge.handleGateway({ type: 'audio.done', responseId: 'first' })
  first.emit('message', Buffer.from(JSON.stringify({ type: 'playback_ended', response_id: 'first' })), false)

  await new Promise(resolve => setImmediate(resolve))
  assert.equal(first.readyState, 3)
  assert.equal(FakeSocket.instances.length, 2)
  const next = FakeSocket.instances[1]
  assert.deepEqual(messageTypes(next), ['output_prepare'])
  assert.equal(statuses.at(-1).reason, 'next_response')

  next.emit('message', Buffer.from(JSON.stringify({ type: 'output_prepared' })), false)
  bridge.handleGateway({ type: 'audio.delta', responseId: 'second', sampleRate: 24_000,
    audio: Buffer.from([3, 4]).toString('base64') })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(FakeSocket.instances.length, 2)
  assert.deepEqual(messageTypes(next), ['output_prepare', 'audio_start'])
  output.stop()
})

test('sleep during playback prevents preparing another socket', async () => {
  const output = makeOutput()
  const bridge = new M1AudioBridge({ input: { start() {}, stop() {}, setSuppressed() {} }, output })
  bridge.handleGateway({ type: 'voice.sleep', state: 'awake' })
  await new Promise(resolve => setImmediate(resolve))
  const socket = FakeSocket.instances[0]
  socket.emit('message', Buffer.from(JSON.stringify({ type: 'output_prepared' })), false)
  bridge.handleGateway({ type: 'audio.delta', responseId: 'first', sampleRate: 24_000,
    audio: Buffer.from([1, 2]).toString('base64') })
  await new Promise(resolve => setImmediate(resolve))
  bridge.handleGateway({ type: 'voice.sleep', state: 'sleeping' })
  socket.emit('message', Buffer.from(JSON.stringify({ type: 'playback_ended', response_id: 'first' })), false)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(FakeSocket.instances.length, 1)
  output.stop()
})
