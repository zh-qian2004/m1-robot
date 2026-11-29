import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

test('client actions allow the bounded vendor search and approach lifecycle to finish', async () => {
  const source = await readFile(new URL(
    '../bundle/server/src/client/client-action-port.mjs', import.meta.url,
  ), 'utf8')
  assert.match(source, /timeoutMs = 28_000/)
  assert.match(source, /Number\(timeoutMs\) \|\| 28_000/)
  assert.match(source, /timeoutMs = this\.timeoutMs/)
})
