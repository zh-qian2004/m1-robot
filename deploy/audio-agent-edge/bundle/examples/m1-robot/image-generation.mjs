import { randomUUID } from 'node:crypto'
import { mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'

export class ImageGenerator {
  constructor({ apiKey, directory, endpoint = 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation',
    model = 'qwen-image-2.0-pro', fetchImpl = globalThis.fetch } = {}) {
    Object.assign(this, { apiKey, directory, endpoint, model, fetchImpl })
  }
  async generate(prompt, { signal } = {}) {
    if (!this.apiKey) throw new Error('未配置百炼生图凭据')
    if (typeof prompt !== 'string' || !prompt.trim() || prompt.length > 2000) throw new Error('绘图描述须为 1–2000 字符')
    const timeout = AbortSignal.timeout(120_000)
    const requestSignal = signal ? AbortSignal.any([signal, timeout]) : timeout
    const response = await this.fetchImpl(this.endpoint, { method: 'POST',
      headers: { Authorization: `Bearer ${this.apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: this.model, input: { messages: [{ role: 'user', content: [{ text: prompt }] }] },
        parameters: { size: '512*512', n: 1, watermark: false } }), signal: requestSignal })
    const data = await response.json()
    if (!response.ok || data.code) throw new Error(`百炼生图失败：${response.status} ${data.code || ''} ${data.message || ''}`.split(this.apiKey).join('[REDACTED]'))
    const url = data.output?.choices?.flatMap(x => x.message?.content || []).find(x => x.image)?.image
    if (!url || new URL(url).protocol !== 'https:') throw new Error('生图响应没有 HTTPS 图片地址')
    const download = await this.fetchImpl(url, { signal: requestSignal })
    if (!download.ok) throw new Error(`下载生成图片失败：HTTP ${download.status}`)
    const limit = 20 * 1024 * 1024
    if (Number(download.headers.get('content-length')) > limit) throw new Error('图片超过 20 MB')
    const chunks = []; let bytes = 0
    for await (const chunk of download.body) {
      bytes += chunk.length
      if (bytes > limit) { await download.body.cancel?.().catch(() => {}); throw new Error('图片超过 20 MB') }
      chunks.push(chunk)
    }
    const filePath = join(this.directory, `${randomUUID()}.png`)
    await mkdir(this.directory, { recursive: true, mode: 0o700 })
    await writeFile(filePath, Buffer.concat(chunks), { mode: 0o600 })
    return { generated: true, file_path: filePath, model: this.model, bytes, request_id: data.request_id }
  }
}
