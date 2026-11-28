import { AcpProcessClient } from './server/src/backend/adapters/acp/process-client.mjs'

const base = '/userdata/developer/audio-agent'
const client = new AcpProcessClient({
  label: 'Qwen Code edge smoke',
  command: `${base}/runtime/qwen-code-0.27.2/node_modules/.bin/qwen`,
  args: ['--acp', '--bare'],
  cwd: `${base}/data/workspace`,
  env: {
    ...process.env,
    PATH: `${base}/runtime/node/bin:${process.env.PATH ?? ''}`,
    TMPDIR: `${base}/run/tmp`,
    XDG_CONFIG_HOME: `${base}/config`,
  },
  timeoutMs: 20_000,
})

try {
  const result = await client.start()
  console.log(JSON.stringify({
    protocolVersion: result.protocolVersion,
    agentInfo: result.agentInfo,
    agentCapabilities: result.agentCapabilities,
  }, null, 2))
} finally {
  await client.close()
}
