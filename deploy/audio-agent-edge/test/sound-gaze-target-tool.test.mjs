import assert from 'node:assert/strict'
import test from 'node:test'

import { DashboardClient } from '../bundle/examples/m1-robot/dashboard-client.mjs'
import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'
import { SpeakerIdentityBridge } from '../bundle/examples/m1-robot/speaker-identity.mjs'

const name = 'm1_set_listening_target'
const getName = 'm1_get_listening_target'
const path = '/api/audio/sound-gaze/target'
const profile = { speaker_id: 'speaker-1', display_name: '小张' }

test('setting an enrolled target enables both sound gaze and dialogue filtering', async () => {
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
      return Response.json({
        ...body,
        conversation_filter_enabled: Boolean(body.speaker_id),
      })
    },
  })
  const tools = new M1RobotTools({ dashboard, speakers })
  for (const includeBackgroundTools of [false, true]) {
    const names = tools.definitions({ includeBackgroundTools }).map(tool => tool.name)
    assert.ok(names.includes(name))
    assert.ok(names.includes(getName))
    assert.ok(!names.includes('m1_set_sound_gaze_target'))
  }
  const result = await tools.handle({ name, arguments: { action: 'set', display_name: ' 小张 ' } })
  assert.equal(result.status, 'completed')
  assert.equal(result.output.display_name, profile.display_name)
  assert.equal(result.output.status, 'selected')
  assert.equal(result.output.conversation_filter_enabled, true)
  assert.deepEqual(calls, [
    ['/api/speakers', 'GET'],
    [path, 'PUT', { speaker_id: profile.speaker_id }],
  ])
})

test('reading the listening target reports the persistent selection, not a turn identity', async () => {
  const calls = []
  const dashboard = new DashboardClient({
    baseUrl: 'http://localhost:8080',
    fetchImpl: async (url, init) => {
      calls.push([url.pathname, init.method])
      return Response.json({
        speaker_id: profile.speaker_id,
        conversation_filter_enabled: true,
        profiles_available: true,
        profiles: [profile],
      })
    },
  })
  const tools = new M1RobotTools({ dashboard, speakers: {} })
  const result = await tools.handle({ name: getName, arguments: {} })

  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'selected')
  assert.equal(result.output.speaker_id, profile.speaker_id)
  assert.equal(result.output.display_name, profile.display_name)
  assert.equal(result.output.conversation_filter_enabled, true)
  assert.deepEqual(calls, [[path, 'GET']])
})

test('reading a cleared or unavailable listening target never invents a speaker', async () => {
  for (const [payload, expected] of [
    [{ speaker_id: null, conversation_filter_enabled: false, profiles_available: true, profiles: [] }, 'cleared'],
    [{ speaker_id: profile.speaker_id, conversation_filter_enabled: false, profiles_available: false, profiles: [] }, 'unavailable'],
  ]) {
    const tools = new M1RobotTools({
      speakers: {}, dashboard: { getListeningTarget: async () => payload },
    })
    const result = await tools.handle({ name: getName, arguments: {} })
    assert.equal(result.status, 'completed')
    assert.equal(result.output.status, expected)
    assert.equal(result.output.display_name, null)
  }
})

test('clearing the sound-gaze target works without a profile lookup', async () => {
  const tools = new M1RobotTools({
    speakers: { list: () => assert.fail('clear should not look up profiles') },
    dashboard: { setSoundGazeTarget: async speakerId => {
      assert.equal(speakerId, null)
      return { speaker_id: speakerId, conversation_filter_enabled: false }
    } },
  })
  const result = await tools.handle({ name, arguments: { action: 'clear' } })
  assert.equal(result.status, 'completed')
  assert.equal(result.output.status, 'cleared')
  assert.equal(result.output.speaker_id, null)
  assert.equal(result.output.conversation_filter_enabled, false)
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
