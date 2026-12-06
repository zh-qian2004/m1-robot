#!/usr/bin/env node
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { spawn } from 'node:child_process'
import { dirname, join, sep } from 'node:path'
import { realpath } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { resolveRuntimePaths } from '../../shared/runtime-paths.mjs'
import { ImageGenerator } from './image-generation.mjs'
import { renderTextImage } from './text-renderer.mjs'

const generator = new ImageGenerator({ apiKey: process.env.M1_IMAGE_API_KEY || process.env.OPENAI_API_KEY,
  directory: process.env.M1_IMAGE_DIRECTORY || join(resolveRuntimePaths().dataDirectory, 'generated-images'),
  ...(process.env.M1_IMAGE_ENDPOINT ? { endpoint: process.env.M1_IMAGE_ENDPOINT } : {}),
  ...(process.env.M1_IMAGE_MODEL ? { model: process.env.M1_IMAGE_MODEL } : {}) })
let busy = false
let renderer
function display(file, seconds) {
  return new Promise((resolve, reject) => {
    const script = join(dirname(fileURLToPath(import.meta.url)), 'display-generated-image.py')
    const child = renderer = spawn('/bin/sh', ['-c', '. /middleware/humble/setup.sh >/dev/null 2>&1; export ROS_LOG_DIR=/userdata/vision_service/logs; export LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty:$LD_LIBRARY_PATH; renderer_py=/userdata/vision_service/.venv/bin/python; test -x "$renderer_py" || renderer_py=/userdata/developer/dashboard/.venv/bin/python; exec "$renderer_py" "$1" "$2" "$3"', 'display-image', script, file, String(seconds)],
      { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
    let buffer = '', errors = '', ready = false
    const timer = setTimeout(() => { child.kill(); reject(new Error(`屏幕接收图像超时：${errors}`)) }, 40_000)
    child.stderr.on('data', data => { errors = (errors + data).slice(-1000) })
    child.stdout.on('data', data => {
      buffer += data
      if (buffer.includes('DISPLAY_SUBMITTED')) { ready = true; clearTimeout(timer); resolve({ state: 'submitted', duration_seconds: seconds, completion_confirmed: false }) }
    })
    child.on('error', error => { clearTimeout(timer); reject(error) })
    child.on('close', code => { clearTimeout(timer); if (renderer === child) renderer = null; if (!ready) reject(new Error(`屏幕显示失败 (${code})：${errors}`)) })
  })
}
const definition = { name: 'm1_draw_image', description: '根据用户要求调用百炼生成图片并保存到机器人；默认展示到头部屏幕30秒，然后恢复表情。仅在用户要求绘图时调用。生成成功与屏幕提交结果分别返回；submitted只表示已发送。', inputSchema: { type: 'object', properties: { prompt: { type: 'string', minLength: 1, maxLength: 2000 }, display: { type: 'boolean', default: true }, duration_seconds: { type: 'integer', minimum: 5, maximum: 120, default: 30 } }, required: ['prompt'], additionalProperties: false } }
const showDefinition = { name: 'm1_show_image', description: '把已有生成图片重新展示到头部屏幕，不调用生图模型；使用 m1_draw_image 返回的 file_path。默认展示30秒后恢复表情。', inputSchema: { type: 'object', properties: { file_path: { type: 'string' }, duration_seconds: { type: 'integer', minimum: 5, maximum: 120, default: 30 } }, required: ['file_path'], additionalProperties: false } }
const textDefinition = { name: 'm1_show_text', description: '在机器人头部屏幕显示指定文字时必须优先使用本工具，不要改用 m1_draw_image，也不要检查系统字体。工具内置 Noto Sans CJK SC 中文字体，不依赖 /usr/share/fonts；支持中英文、自动换行、字号和前景/背景色，不调用生图模型。默认显示30秒后恢复表情。', inputSchema: { type: 'object', properties: { text: { type: 'string', minLength: 1, maxLength: 240 }, duration_seconds: { type: 'integer', minimum: 5, maximum: 120, default: 30 }, font_size: { type: 'integer', minimum: 16, maximum: 40, default: 30 }, text_color: { type: 'string', pattern: '^#[0-9A-Fa-f]{6}$', default: '#FFFFFF' }, background_color: { type: 'string', pattern: '^#[0-9A-Fa-f]{6}$', default: '#101820' } }, required: ['text'], additionalProperties: false } }
const server = new Server({ name: 'm1-image', version: '1.1.0' }, { capabilities: { tools: {} } })
server.setRequestHandler(ListToolsRequestSchema, async () => ({ tools: [definition, showDefinition, textDefinition] }))
server.setRequestHandler(CallToolRequestSchema, async request => {
  if (![definition.name, showDefinition.name, textDefinition.name].includes(request.params.name)) return { isError: true, content: [{ type: 'text', text: 'Unknown image tool' }] }
  if (busy || renderer) return { isError: true, content: [{ type: 'text', text: '当前绘图或图片展示尚未结束，请稍后再试。' }] }
  busy = true
  try {
    const args = request.params.arguments || {}
    const seconds = args.duration_seconds ?? 30
    if (!Number.isInteger(seconds) || seconds < 5 || seconds > 120 || (args.display !== undefined && typeof args.display !== 'boolean')) throw new Error('显示参数无效')
    if (request.params.name === textDefinition.name) {
      const rendered = await renderTextImage(args.text, {
        directory: generator.directory,
        fontSize: args.font_size ?? 30,
        textColor: args.text_color,
        backgroundColor: args.background_color,
      })
      const result = { text: args.text, ...rendered, display: await display(rendered.file_path, seconds) }
      return { content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result }
    }
    if (request.params.name === showDefinition.name) {
      const directory = await realpath(generator.directory)
      const file = await realpath(args.file_path)
      if (!file.startsWith(directory + sep)) throw new Error('仅支持已生成图片目录内的文件')
      const result = { file_path: file, display: await display(file, seconds) }
      return { content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result }
    }
    const image = await generator.generate(args.prompt)
    if (args.display !== false) {
      try { image.display = await display(image.file_path, seconds) }
      catch (error) { image.display = { state: 'failed', error: error.message }; image.user_message = '图片已生成，但屏幕显示失败。' }
    } else image.display = { state: 'not_requested' }
    return { content: [{ type: 'text', text: JSON.stringify(image) }], structuredContent: image }
  } catch (error) {
    return { isError: true, content: [{ type: 'text', text: String(error.message).split(generator.apiKey || '\0').join('[REDACTED]') }] }
  } finally { busy = false }
})
for (const event of ['SIGTERM', 'SIGINT']) process.once(event, async () => { renderer?.kill(); await server.close(); process.exit() })
process.stdin.on('end', () => renderer?.kill())
await server.connect(new StdioServerTransport())
