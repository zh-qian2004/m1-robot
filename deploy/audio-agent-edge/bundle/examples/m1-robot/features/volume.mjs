import { DashboardError } from '../dashboard-client.mjs'

export function volumeFeature({ dashboard }) {
  return {
    id: 'volume',
    tools: [{
      name: 'm1_set_volume',
      description: '设置 M1 扬声器音量百分比。允许范围为 0–60%；更高音量会被拒绝。',
      inputSchema: {
        type: 'object',
        properties: { percent: { type: 'integer', minimum: 0, maximum: 60 } },
        required: ['percent'],
        additionalProperties: false,
      },
      response_on_success: 'auto',
      async run(args) {
        const percent = Number(args.percent)
        if (!Number.isInteger(percent) || percent < 0) {
          throw new DashboardError('invalid_volume', '音量必须是 0 到 60 的整数百分比。')
        }
        if (percent > 60) {
          throw new DashboardError(
            'echo_risk_volume_limit',
            '请求的音量超过 60%，已拒绝设置。',
            { detail: { requested_percent: percent, safe_max_percent: 60 } },
          )
        }
        return dashboard.setVolume(percent)
      },
    }],
  }
}
