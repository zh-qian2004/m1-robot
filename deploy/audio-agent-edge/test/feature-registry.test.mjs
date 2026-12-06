import assert from 'node:assert/strict'
import test from 'node:test'
import { M1FeatureRegistry } from '../bundle/examples/m1-robot/features/registry.mjs'

test('feature tool names cannot collide across independent features', () => {
  const feature = id => ({
    id,
    tools: [{ name: 'm1_example', inputSchema: { type: 'object' }, run: async () => id }],
  })
  assert.throws(() => new M1FeatureRegistry([feature('one'), feature('two')]),
    /duplicate M1 tool: m1_example/)
})

test('feature handlers are not exposed in tool definitions', async () => {
  const registry = new M1FeatureRegistry([{
    id: 'example',
    tools: [{ name: 'm1_example', inputSchema: { type: 'object' }, run: async () => 42 }],
  }])
  assert.deepEqual(registry.definitions(), [{ name: 'm1_example', inputSchema: { type: 'object' } }])
  assert.equal(await registry.handle('m1_example', {}), 42)
})
