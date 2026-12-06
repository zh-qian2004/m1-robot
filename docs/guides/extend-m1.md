# 扩展 M1 能力

先阅读[Agent 交互与设计](../architecture/agent-design.md)，确定能力由前台直接调用还是供后台组合，以及如何返回状态、确认完成和停止操作。

从现有服务的能力开始，先确认厂家接口、调用方式及已有验证记录。需要补齐厂家能力时，按[仓库约定](../../AGENTS.md)记录失败条件和证据。

| 要改的能力 | 接入位置 |
| --- | --- |
| 让 Agent 调用一个现有设备能力 | [M1 工具定义与执行](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)，使用 [DashboardClient](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs)访问 Dashboard |
| 新增音频会话处理 | 实现 [AudioProcessor](../../audio_service/src/processors/base.py) 接口，通过 [SessionManager.register()](../../audio_service/src/sessions/session_manager.py) 注册。参考 [输入服务](../../audio_service/src/input_main.py)的声纹处理器装配和会话启停 |
| 新增视觉结果处理 | 在 [VisionService](../../vision_service/src/service.py)中装配处理器、连接结果流并接入启停和状态。参考 [ResultBus](../../vision_service/src/result_bus.py)和 [视觉路由](../../vision_service/src/main.py)中的版本、时间戳与结果接口 |
| 接入独立服务 | 确定服务地址、配置和健康检查。在调用侧新增客户端及超时处理，并将服务加入[部署顺序和健康检查](../deployment/robot.md) |

## 示例：读取 Dashboard 是否就绪

下面用已有的 `GET /api/health` 加一个小工具 `m1_get_dashboard_health`。它返回 Dashboard 健康状态，设备整体状态仍由已有工具提供。现有 `DashboardClient.health()` 已实现请求、超时和 HTTP 错误处理。

1. 在 [robot-tools.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs) 的 `definitions()` 数组中加入一条定义。示例使用默认的空参数 schema。

   ```js
   tool('m1_get_dashboard_health', '用户明确询问 Dashboard 服务是否就绪时，读取其健康状态。'),
   ```

2. 在同文件的 `handle()` 中加入一个分支，复用已有的工具成功和错误回执：

   ```js
   else if (name === 'm1_get_dashboard_health') {
     const { status } = await this.dashboard.health()
     output = { status: status ?? 'unknown' }
   }
   ```

   [语音入口](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs)注册并分派这些工具，[后台 MCP](../../deploy/audio-agent-edge/bundle/examples/m1-robot/backend-mcp.mjs)也从同一份定义读取。按工具的实际使用范围决定是否出现在后台列表。只有需要跨工具协调的对话约定，才补充 [Agent profile](../../deploy/audio-agent-edge/bundle/examples/m1-robot/profile/ASSISTANT.md)。

3. 在 `deploy/audio-agent-edge/test/dashboard-health-tool.test.mjs` 添加离线测试，用替身模拟 Dashboard：

   ```js
   import assert from 'node:assert/strict'
   import test from 'node:test'
   import { DashboardError } from '../bundle/examples/m1-robot/dashboard-client.mjs'
   import { M1RobotTools } from '../bundle/examples/m1-robot/robot-tools.mjs'

   const name = 'm1_get_dashboard_health'

   test('reports Dashboard health without forwarding internal fields', async () => {
     const tools = new M1RobotTools({
       dashboard: { health: async () => ({ status: 'ok', pid: 42 }) },
     })
     assert.ok(tools.definitions().some(definition => definition.name === name))
     assert.deepEqual(await tools.handle({ name, arguments: {} }), {
       status: 'completed',
       output: { status: 'ok' },
     })
   })

   test('preserves the Dashboard error code', async () => {
     const tools = new M1RobotTools({
       dashboard: {
         health: async () => {
           throw new DashboardError('dashboard_timeout', 'Dashboard request timed out')
         },
       },
     })
     const result = await tools.handle({ name, arguments: {} })
     assert.equal(result.status, 'failed')
     assert.equal(result.error.code, 'dashboard_timeout')
   })
   ```

4. 从仓库根目录运行测试和离线构建：

   ```powershell
   node --test deploy/audio-agent-edge/test/dashboard-health-tool.test.mjs
   powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
   ```

   [CI](../../.github/workflows/ci.yml)显式列出要运行的 Agent 测试。提交新增工具的 PR 时，把新增测试加入对应步骤。

## 源码、补丁与发布内容

M1 专用工具、客户端、配置和提示词在 `deploy/audio-agent-edge/bundle/examples/m1-robot/`。通用运行时快照位于 `bundle/server/`、`bundle/shared/` 和 `bundle/cli/`。修改与构建补丁重叠的代码前，检查 [overlays](../../deploy/audio-agent-edge/overlays) 中修改了哪些文件。属于 M1 的补丁行为在相应补丁中维护，涉及上游快照的修改需核对补丁能否在新源码上应用。

[sync-edge.ps1](../../deploy/audio-agent-edge/sync-edge.ps1)会复制 M1 目录顶层的 `.mjs`、`.py` 以及单独列出的配置文件。新增子目录或其他资源文件时，同时更新脚本中的打包路径。构建完成后，打开 `.sync-work/` 中对应的 `*-release-manifest.json`，在 `files[].path` 核对新增的运行时文件。清单校验通过表示已收集的文件哈希匹配，判断一个新文件是否被收集要检查具体路径。

开发电脑的检查入口见[开发与验证](../development.md)，机器人端接口地址见[部署指南](../deployment/robot.md#3-启动独立服务)。
