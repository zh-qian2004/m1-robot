import assert from 'node:assert/strict'
import test from 'node:test'

import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'


test('front tool surface exposes one unambiguous route for each user intent', async () => {
  const tools = new M1RobotTools({ dashboard: {}, speakers: {} })

  for (const includeBackgroundTools of [false, true]) {
    const definitions = tools.definitions({ includeBackgroundTools })
    const names = definitions.map(item => item.name)
    assert.equal(new Set(names).size, names.length)

    assert.ok(names.includes('m1_get_listening_target'))
    assert.ok(names.includes('m1_set_listening_target'))
    assert.ok(names.includes('m1_get_approach_caller_status'))
    assert.ok(!names.includes('m1_set_sound_gaze_target'))
    assert.ok(!names.includes('m1_get_approach_status'))
    assert.ok(!names.includes('m1_approach_person'))
  }
  for (const name of ['m1_approach_person', 'm1_get_approach_status', 'm1_set_sound_gaze_target']) {
    const result = await tools.handle({ name })
    assert.equal(result.status, 'unsupported')
  }
})


test('query tool descriptions state their positive and negative routing boundaries', () => {
  const definitions = new Map(new M1RobotTools({ dashboard: {}, speakers: {} })
    .definitions().map(item => [item.name, item]))

  assert.match(definitions.get('m1_get_listening_target').description, /现在只听谁/)
  assert.match(definitions.get('m1_get_listening_target').description, /不要用于.*我是谁/)
  assert.match(definitions.get('m1_get_speaker').description, /不查询持续生效的只听\/锁定目标/)
  assert.match(definitions.get('m1_set_listening_target').description, /查询当前目标必须使用 m1_get_listening_target/)

  assert.match(definitions.get('m1_get_state').description, /整体概览/)
  assert.match(definitions.get('m1_get_state').description, /不要用于查询某次运动/)
  assert.match(definitions.get('m1_get_motion_status').description, /不要查询组合动作/)
  assert.match(definitions.get('m1_get_sequence_status').description, /m1_execute_sequence/)
  assert.match(definitions.get('m1_get_approach_caller_status').description, /m1_approach_caller/)

  assert.match(definitions.get('m1_get_vision_status').description, /m1_locate_people/)
  assert.match(definitions.get('m1_locate_people').description, /m1_get_vision_status/)
  assert.match(definitions.get('m1_locate_sound').description, /m1_get_listening_target/)
})


test('name binding and voice enrollment descriptions cannot be confused', () => {
  const definitions = new Map(new M1RobotTools({ dashboard: {}, speakers: {} })
    .definitions().map(item => [item.name, item]))

  assert.match(definitions.get('m1_bind_speaker_identity').description, /我叫小明/)
  assert.match(definitions.get('m1_bind_speaker_identity').description, /记住我的声音/)
  assert.match(definitions.get('m1_manage_speaker').description, /记住\/注册\/重新录我的声音/)
  assert.match(definitions.get('m1_manage_speaker').description, /我叫小明/)
})
