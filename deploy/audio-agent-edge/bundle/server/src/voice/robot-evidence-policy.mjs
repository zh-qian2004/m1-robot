import { robotEvidenceRequest } from '../../../shared/robot-evidence.mjs'

export class RobotEvidencePolicy {
  constructor({ supportsTool = () => false } = {}) {
    this.supportsTool = supportsTool
    this.turns = new Map()
  }
  get enabled() { return this.supportsTool('m1_get_speaker') }
  observe(event) {
    if (!this.enabled || !event.turnId) return
    if (event.type === 'turn.started') this.turns.set(event.turnId, { known: false })
    if (event.type === 'transcript.final' && event.role === 'user') {
      const request = robotEvidenceRequest(event.content)
      const completed = this.turns.get(event.turnId)?.completed || []
      this.turns.set(event.turnId, { known: true, valid: true, completed,
        resolved: request && completed.includes(request.tool),
        request: request && this.supportsTool(request.tool) ? request : null })
    }
    if (event.type === 'transcript.discard' && event.role === 'user') {
      this.turns.set(event.turnId, { known: true, valid: false })
    }
    while (this.turns.size > 32) this.turns.delete(this.turns.keys().next().value)
  }
  resultReady({ turnId, toolName }) {
    const turn = this.turns.get(turnId)
    if (turn) { turn.completed ||= []; turn.completed.push(toolName) }
    if (turn?.request?.tool === toolName) turn.resolved = true
  }
  known(turnId) { return !this.enabled || this.turns.get(turnId)?.known === true }
  tracks(turnId) { return this.turns.has(turnId) }
  blocked(turnId) {
    if (!this.enabled) return false
    const turn = this.turns.get(turnId)
    return turn?.valid === false || Boolean(turn?.request && !turn.resolved)
  }
  correction(turnId) {
    const turn = this.turns.get(turnId)
    if (!turn?.request || turn.resolved) return null
    const { tool, args } = turn.request
    return { guardId: 'robot-turn-evidence', instructions:
      `本轮问题需要实际工具证据。先调用 ${tool}，建议参数 ${JSON.stringify(args)}。` +
      '工具返回前的回答尚未播放。根据目标轮次的工具结果回答，历史名字不能确认当前身份。' +
      '只有 verified 才能确认姓名；unknown/pending/unavailable 应如实解释。' +
      '匹配分数不是身份正确概率；明确询问分数时给出工具中的数值和阈值，缺失则说明没有数值。' +
      'transcript 缺失时说明该段没有有效转写，无法确认数数结果或原话。' }
  }
}
