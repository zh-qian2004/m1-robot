import assert from 'node:assert/strict'
import test from 'node:test'

import { DashboardClient } from '../bundle/examples/m1-robot/dashboard-client.mjs'
import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'
import { SpeakerIdentityBridge } from '../bundle/examples/m1-robot/speaker-identity.mjs'

const name = 'm1_set_sound_gaze_target'
const path = '/api/audio/sound-gaze/target'
const profile = { speaker_id: 'speaker-1', display_name: '小张' }

test('setting an enrolled sound-gaze target uses its profile without a current speaker identity', async () => {
  const calls = []
  const speakers = new SpeakerIdentityBridge({
    baseUrl: 'http://localhost:8093', eventUrl: 'ws://localhost:8093/ws/speakers/events',
    WebSocketImpl: class {},
    fetchImpl: async (url, init) => {
      calls.push([new URL(url).pathname, init.method])
      return Response.json({ items: [profile] })
    },
  })
  const dashboard = new DashboardClient({
    baseUrl: 'http://localhost:8080',
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body)
      calls.push([url.pathname, init.method, body])
      return Response.json(body)
    },
  })
  const tools = new M1RobotTools({ dashboard, speakers })
  for (const includeBackgroundTools of [false, true]) {
    assert.ok(tools.definitions({ includeBackgroundTools }).some(tool => tool.name === name))
  }
  const result = await tools.handle({ name, arguments: { action: 'set', display_name: ' 小张 ' } })
  assert.equal(result.status, 'completed')
  assert.equal(result.output.display_name, profile.display_name)
  assert.equal(result.output.status, 'selected')
  assert.deepEqual(calls, [
    ['/api/speakers', 'GET'],
    [path, 'PUT', { speaker_id: profile.speaker_id }],
  ])
})

test('clearing the sound-gaze target works without a profile lookup', async () => {
  const tools = new M1RobotTools({
    speakers: { list: () => assert.fail('clear should not look up profiles') },
    dashboard: { setSoundGazeTarget: async speakerId => {
      assert.equal(speakerId, null)
      return { speaker_id: speakerId }
    } },
  })
  const result = await tools.handle({ name, arguments: { action: 'clear' } })
  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'cleared')
  assert.equal(result.output.speaker_id, null)
})

test('an unknown or ambiguous name leaves the sound-gaze target unchanged', async () => {
  const tools = new M1RobotTools({
    speakers: { list: async () => ({ items: [profile, { ...profile, speaker_id: 'speaker-2' }] }) },
    dashboard: { setSoundGazeTarget: () => assert.fail('no target should be written') },
  })
  for (const [display_name, code] of [['小李', 'speaker_not_found'], ['小张', 'ambiguous_speaker_name']]) {
    const result = await tools.handle({ name, arguments: { action: 'set', display_name } })
    assert.equal(result.status, 'failed')
    assert.equal(result.error.code, code)
  }
})
