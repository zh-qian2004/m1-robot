import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { access, mkdir, rm, writeFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const WIDTH = 296
const HEIGHT = 240
const MIN_FONT_SIZE = 16
const DEFAULT_FONT_SIZE = 30
const DEFAULT_TEXT_COLOR = '#FFFFFF'
const DEFAULT_BACKGROUND_COLOR = '#101820'

function displayUnits(text) {
  return [...text].reduce((sum, character) => sum + (/^[\u0000-\u00ff]$/u.test(character) ? 1 : 2), 0)
}

function takeUnits(text, limit) {
  let used = 0
  let output = ''
  for (const character of text) {
    const units = /^[\u0000-\u00ff]$/u.test(character) ? 1 : 2
    if (used + units > limit) break
    output += character
    used += units
  }
  return output
}

function wrapParagraph(paragraph, maxUnits) {
  if (!paragraph) return ['']
  const lines = []
  let line = ''
  let units = 0
  for (const character of paragraph) {
    const characterUnits = /^[\u0000-\u00ff]$/u.test(character) ? 1 : 2
    if (line && units + characterUnits > maxUnits) {
      lines.push(line.trimEnd())
      line = character === ' ' ? '' : character
      units = character === ' ' ? 0 : characterUnits
    } else {
      line += character
      units += characterUnits
    }
  }
  if (line || !lines.length) lines.push(line.trimEnd())
  return lines
}

export function layoutText(value, { fontSize = DEFAULT_FONT_SIZE } = {}) {
  const text = String(value || '').replace(/\r\n?/g, '\n').trim()
  if (!text || text.length > 240) throw new Error('显示文字须为 1–240 个字符')
  const requested = Number(fontSize)
  if (!Number.isInteger(requested) || requested < MIN_FONT_SIZE || requested > 40) {
    throw new Error('字号须为 16–40 的整数')
  }
  for (let size = requested; size >= MIN_FONT_SIZE; size -= 1) {
    const lineSpacing = Math.max(4, Math.round(size * .24))
    const maxUnits = Math.max(4, Math.floor((WIDTH - 32) * 2 / size))
    const maxLines = Math.max(1, Math.floor((HEIGHT - 32 + lineSpacing) / (size + lineSpacing)))
    const lines = text.split('\n').flatMap(paragraph => wrapParagraph(paragraph, maxUnits))
    if (lines.length <= maxLines) {
      return { text, lines, fontSize: size, lineSpacing, maxUnits, truncated: false }
    }
    if (size === MIN_FONT_SIZE) {
      const visible = lines.slice(0, maxLines)
      const last = takeUnits(visible.at(-1), Math.max(1, maxUnits - 2)).trimEnd()
      visible[visible.length - 1] = `${last}…`
      return { text, lines: visible, fontSize: size, lineSpacing, maxUnits, truncated: true }
    }
  }
}

function normalizeColor(value, fallback) {
  const color = String(value || fallback).toUpperCase()
  if (!/^#[0-9A-F]{6}$/.test(color)) throw new Error('颜色须使用 #RRGGBB 格式')
  return color
}

function filterValue(value) {
  return String(value).replaceAll('\\', '\\\\').replaceAll(':', '\\:').replaceAll("'", "\\'")
}

function runFfmpeg(args, { timeoutMs = 15_000 } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn('ffmpeg', args, { stdio: ['ignore', 'ignore', 'pipe'], windowsHide: true })
    let errors = ''
    let settled = false
    const finish = error => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      error ? reject(error) : resolve()
    }
    const timer = setTimeout(() => {
      child.kill()
      finish(new Error(`文字渲染超时：${errors}`))
    }, timeoutMs)
    child.stderr.on('data', data => { errors = (errors + data).slice(-1200) })
    child.on('error', error => finish(error))
    child.on('close', code => finish(code === 0 ? null : new Error(`文字渲染失败 (${code})：${errors}`)))
  })
}

export async function renderTextImage(value, {
  directory,
  fontSize = DEFAULT_FONT_SIZE,
  textColor = DEFAULT_TEXT_COLOR,
  backgroundColor = DEFAULT_BACKGROUND_COLOR,
  fontPath = process.env.M1_DISPLAY_FONT || join(dirname(fileURLToPath(import.meta.url)), 'assets', 'NotoSansCJKsc-Regular.otf'),
} = {}) {
  if (!directory) throw new Error('未配置文字图像目录')
  await access(fontPath)
  const layout = layoutText(value, { fontSize })
  const foreground = normalizeColor(textColor, DEFAULT_TEXT_COLOR)
  const background = normalizeColor(backgroundColor, DEFAULT_BACKGROUND_COLOR)
  await mkdir(directory, { recursive: true, mode: 0o700 })
  const id = randomUUID()
  const textPath = join(directory, `.${id}.txt`)
  const filePath = join(directory, `${id}-text.png`)
  await writeFile(textPath, layout.lines.join('\n'), { mode: 0o600 })
  const drawText = [
    `fontfile='${filterValue(fontPath)}'`,
    `textfile='${filterValue(textPath)}'`,
    `fontcolor=0x${foreground.slice(1)}`,
    `fontsize=${layout.fontSize}`,
    `line_spacing=${layout.lineSpacing}`,
    'x=(w-text_w)/2',
    'y=(h-text_h)/2',
  ].join(':')
  try {
    await runFfmpeg(['-v', 'error', '-f', 'lavfi', '-i',
      `color=c=0x${background.slice(1)}:s=${WIDTH}x${HEIGHT}:d=0.1`,
      '-vf', `drawtext=${drawText}`, '-frames:v', '1', '-y', filePath])
  } finally {
    await rm(textPath, { force: true })
  }
  return {
    file_path: filePath,
    width: WIDTH,
    height: HEIGHT,
    font_size: layout.fontSize,
    line_count: layout.lines.length,
    truncated: layout.truncated,
    text_color: foreground,
    background_color: background,
  }
}
