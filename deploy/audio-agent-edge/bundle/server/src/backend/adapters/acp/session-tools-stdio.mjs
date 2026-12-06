// Qwen Code receives stdio MCP; authentication stays on the private loopback hop.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { ListToolsRequestSchema, CallToolRequestSchema } from '@modelcontextprotocol/sdk/types.js'

const url = new URL(process.env.QWAUDIO_SESSION_MCP_URL)
if (!['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) || url.protocol !== 'http:') throw new Error('Session MCP must use loopback HTTP')
const remote = new Client({ name: 'qwaudio-session-proxy', version: '1.0.0' })
await remote.connect(new StreamableHTTPClientTransport(url, {
  requestInit: { headers: { Authorization: `Bearer ${process.env.QWAUDIO_SESSION_MCP_TOKEN}` } },
}))
const server = new Server({ name: 'qwen_audio_agent', version: '1.0.0' }, {
  capabilities: { tools: {} }, instructions: remote.getInstructions(),
})
server.setRequestHandler(ListToolsRequestSchema, request => remote.listTools(request.params))
server.setRequestHandler(CallToolRequestSchema, request => remote.callTool(request.params, undefined, { timeout: 180_000 }))
let closing = false
async function close() { if (closing) return; closing = true; await remote.close(); await server.close() }
for (const event of ['SIGTERM', 'SIGINT']) process.once(event, () => { void close() })
process.stdin.on('end', () => { void close() })
await server.connect(new StdioServerTransport())
