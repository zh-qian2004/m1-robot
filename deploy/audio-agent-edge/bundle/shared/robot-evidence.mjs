// Narrow, on-demand grounding for multi-speaker robot questions.
export function concatenatedCountingSequence(text = '') {
  const normalized = String(text).normalize('NFKC').trim()
  const digits = normalized.match(/^(\d{3,})(?=$|[\s。，、！？,.!?;；])/)?.[1]
  if (!digits || digits.length > 1024) return null
  for (let width = 1; width <= 3 && width < digits.length; width += 1) {
    const first = digits.slice(0, width)
    if (first.length > 1 && first.startsWith('0')) continue
    const start = Number(first)
    for (const step of [1, -1]) {
      let offset = 0, number = start, count = 0
      while (number >= 0 && offset < digits.length && count < 200) {
        const token = String(number)
        if (!digits.startsWith(token, offset)) break
        offset += token.length
        count += 1
        number += step
      }
      if (offset === digits.length && count >= 3) {
        return { start, end: number - step, step, count, source: 'consecutive_digit_sequence' }
      }
    }
  }
  return null
}

export function isCountingTranscript(text = '') {
  return /(?:\d\s*[、，,. ]\s*\d|[一二三四五六七八九十]{3,}|one.*two.*three)/i.test(text)
    || concatenatedCountingSequence(text) !== null
}

export function robotEvidenceRequest(text = '') {
  const value = String(text).trim()
  if (/(置信度|匹配分数|匹配度|相似度|confidence|match score)/i.test(value)) {
    const target = /(上一[句轮次]|前一句|刚才那句|刚刚那句|上一次发言|previous (?:utterance|sentence)|last sentence)/i.test(value)
      ? 'previous' : /(这句话|本句话|当前这轮|我这次|this (?:utterance|sentence))/i.test(value)
        ? 'current' : 'last_query'
    return { tool: 'm1_get_speaker', args: { target }, kind: 'score' }
  }
  if (/(数到(了)?多少|数到(了)?几|数了几个|count.*(?:how many|how far)|what number)/i.test(value)) {
    return { tool: 'm1_get_utterance', args: { target: 'search', subject: 'counting' }, kind: 'content' }
  }
  if (/(刚才|刚刚|上一[轮句个]|之前).*(说了?什么|说的是|哪句话)|what did .*say/i.test(value)) {
    return { tool: 'm1_get_utterance', args: { target: 'previous' }, kind: 'content' }
  }
  if (/(是谁|谁在说话|谁说的|谁问的|谁的声音|我叫什么|我叫啥|我的名字|我是谁|什么名字|who am i|who (?:was|is|said|asked|spoke)|what is my name)/i.test(value)
      && !/(你叫什么|你叫啥|你的名字|你是谁|who are you|what is your name)/i.test(value)) {
    const historical = /(刚才|刚刚|上一[轮句个人]|之前|数数|counting|previous|last speaker)/i.test(value)
    return { tool: 'm1_get_speaker', args: /数数|counting/i.test(value)
      ? { target: 'search', subject: 'counting' }
      : { target: historical ? 'previous' : 'current' }, kind: 'identity' }
  }
  return null
}
