# Agent 交互与设计

M1 的交互目标是让用户用自然语言提出需求，机器人选择合适的能力执行，并根据真实结果继续交流。Tool calling 是模型与设备能力之间的契约：模型负责理解意图、选择工具和组织回应，端侧程序负责把结构化请求落实为可观察、可停止的操作。

本文说明当前代码的分工和交互约定。工具是否可用还取决于配置、服务与设备状态，具体范围见[功能清单](../reference/agent-capabilities.md)。唤醒和设备接入运行在端侧，实时前台与 Qwen Code 后台使用配置连接的模型服务。

## 从用户意图到执行结果

一次典型的机器人工具交互经历以下过程：

1. **理解本轮需求。** 唤醒后，音频桥接将语音送入实时会话，前台结合对话上下文理解用户意图。普通交谈可以直接回答；查询现实状态或执行动作需要调用相应工具。
2. **选择可用能力。** 端侧向 Gateway 注册工具名称、用途和参数 schema，Gateway 将它们提供给实时模型。模型输出工具名称和结构化参数，例如 `m1_move(direction="forward", duration_ms=1000)`。
3. **执行并检查条件。** Gateway 将机器人工具请求交给端侧处理器。处理器核对参数和当前状态，经 Dashboard、音频或视觉服务访问设备；厂家已有的动作、跟随和规划能力优先复用。
4. **返回事实。** 工具返回结构化结果或错误，Gateway 将结果交回前台模型。模型据此回答、补充查询或选择后续工具；需要等待的任务保留关联 ID，通过状态查询或后续事件取得结果。
5. **完成用户交互。** 根据执行事实简短反馈，或在结果直接可见时保持安静。服务失败、信息缺失和完成未确认都应如实表达。

下面以机器人工具为例，展示前台和后台如何复用执行能力：

```mermaid
flowchart LR
    U[用户语音] <--> F[实时前台]
    F -->|结构化工具调用| T[M1 工具适配]
    F -->|开放任务| B[后台 Agent]
    B <-->|MCP 工具调用与回执| T
    T --> S[本机服务与厂家能力]
    S -->|执行结果与任务状态| T
    T -->|回执与终态事件| F
    B -->|进度、结果或追问| F
```

工具的 `description` 说明何时调用，`inputSchema` 定义参数，处理器落实执行约束。参数 schema 和提示词都不能替代服务端检查。比如用户明确要求前进时，前台直接调用移动工具，充电状态、底座状态和动作时限由工具及控制服务检查，避免要求模型在每次动作前自行拼接一组检查。

## 前台与后台按任务性质分工

| 用户需求 | 交互路径 | 这样分工的目的 |
| --- | --- | --- |
| “现在多少电”“向前走一下” | 前台直接调用状态或动作工具 | 明确请求尽快取得事实或开始执行 |
| “先挥手，再把手臂复位” | 一次 `m1_execute_sequence`，由控制器按顺序执行 | 前一步确认完成后再继续，失败终止剩余步骤 |
| “过来”“靠近我” | 专用 `m1_approach_caller`，由靠近控制器管理长动作 | 前台及时受理，厂家会话执行跟踪与规划，无需模型逐步操纵底盘 |
| “帮我查资料并整理一份方案”，或需要持续观察的开放目标 | `spawn_thinking` 创建后台任务 | 把目标和成功条件交给后台，前台继续对话 |
| “进展怎么样”“再加上这个要求”“取消任务” | `get_agent_task_status`、`update_agent_task`、`cancel_agent_task` | 保持与同一任务关联，允许用户在执行中调整需求 |

区分依据是任务是否已有明确的执行入口。一个靠近动作可能持续较久，仍由专用工具提交；它的执行控制已经封装在服务中。开放目标才需要后台 Agent 继续推理、观察和选择工具。

后台通过 `m1-robot` MCP 复用 `M1RobotTools`，并有 `m1_wait_for_motion` 等等待工具。其物理任务约定是“观察 → 选择一个有限动作 → 等待对应 operation 的结果 → 再观察”，根据新结果决定下一步。启动器另提供 `m1-image` MCP。具体开放任务的效果仍需单独验收，注册了工具不代表任意目标都已实现。

## 工具回执与物理完成分开

工具调用、后台工作和物理操作各有生命周期。开发者尤其需要区分以下字段：

| 结果或标识 | 可以说明什么 |
| --- | --- |
| 工具外层 `status: completed` | 工具处理器已正常返回；需继续解释 `output` 中的业务结果 |
| `accepted: true` | 控制服务已受理请求，可能仍在准备或执行 |
| `operation_id` / `sequence_id` | 关联同一次物理操作或动作序列，查询和等待时沿用 |
| `completion_confirmed` 与业务终态 | 判断物理操作是否已确认完成；失败、取消和停稳未确认分别处理 |
| `task_id` | 关联后台 Agent 工作；一项工作可以包含多个工具调用和物理操作 |

例如，靠近工具可以先返回 `searching`，随后由 `ApproachLifecycle` 观察同一个 `operation_id`。只有 `arrived` 且 `completion_confirmed=true` 时，终态事件才给出“我到了”。观察器负责读取和反馈，运动超时、丢目标停止和车轮停稳确认由 Dashboard 控制器处理。当前终态观察与投递有时限，不保证断线后无限重试。

用户问“你看到人了吗”时，应引用新鲜的视觉结果；用户问“我是谁”时，应引用对应讲话轮次的身份结果。旧对话中的姓名或之前看到的人不能替代当前观测。这让工具结果成为后续决策的依据，也保留了“未知”和“尚未确认”的状态。

## 反馈符合面对面交互

交互约定是先执行明确请求，再按结果决定如何说话。普通动作成功且结果直接可见时可以保持安静；需要明显等待时简短告知；执行失败时说明可确认的原因。内部 ID、路径、传感器字段和原始 JSON 留在诊断记录中，用户询问技术状态时再解释。

靠近任务接单后只简短回应一次，找到人或开始移动等中间状态在用户询问时报告，最终结果再主动反馈。工具的成功播报策略用于减少重复回应；异步任务通过后续结果事件回到对话。模型不能因自己说了“好的”就推断动作已经开始或完成。

这部分由 [M1 profile](../../deploy/audio-agent-edge/bundle/examples/m1-robot/profile/ASSISTANT.md)、工具描述和运行时交付策略共同表达；profile 的当前注入限制见下文。

## 打断对话、取消任务与停止运动

| 用户操作 | 处理范围 |
| --- | --- |
| 在播报中插话 | 中断事件取消当前音频输出，让实时会话继续处理新输入 |
| 取消后台工作 | `cancel_agent_task` 请求取消对应后台任务，不自动等同于底盘已停稳 |
| “停下”“别动”或紧急停止 | 前台直接调用 `m1_stop` / `m1_emergency_stop`，通过 Dashboard 停止并收尾相关动作、靠近和头部跟随 |
| “进入休眠”“先别听了” | `m1_sleep` 进入语音待机，保留后台任务与当前运动状态 |

取消包含运动的开放任务时，M1 的交互约定要求取消后台工作并另外调用 `m1_stop`。这两步是不同操作，不能把中断语音输出或取消后台任务的回执当成停车证据。停止与急停保留在前台，控制服务还独立实施时限和状态检查。

## 新增能力时延续哪些设计

- **先复用服务和厂家能力，再暴露工具。** 工具表达用户能理解的意图，例如“靠近呼叫者”或“查询人员”，服务封装协议、执行流程和设备约束。
- **把调用契约写完整。** 写清用途、必需参数、单位、允许范围、成功结果和失败原因。运行时检查参数与当前状态，返回可供模型决策的结构化结果。
- **为持续操作提供生命周期。** 定义关联 ID、状态查询、完成条件、超时及停止方式。一次提交被受理后，后续查询沿用该 ID，避免重复提交同一动作。
- **按交互性质选择入口。** 明确能力可以前台直调，开放目标通过后台组合观察与动作。前后台尽量共享执行实现，只有可用工具和交互方式按各自场景调整。
- **让用户反馈有依据。** 分清受理、执行、完成和失败，决定何时回应、何时保持安静；用替身或回放验证正常、拒绝、超时和取消等相关路径，再做所需实机验收。

具体接入步骤见[扩展 M1 能力](../guides/extend-m1.md)。

## 专用路径与当前限制

明确的“过来”指令还可以通过实时转写桥接和本地 ASR 专用路径触发，减少等待模型调用的延迟。这些入口复用靠近工具的上下文与执行管理；同一已绑定讲话轮次复用请求标识和任务，避免重复启动。缺少讲话轮次时存在临时上下文，不能据此承诺所有重连或重试都严格只执行一次。发布时的实际接线包含 [overlays](../../deploy/audio-agent-edge/overlays)，需结合补丁阅读主入口。

本次文档核对还发现三项实现与交互约定之间的差异：

- **M1 profile 的权威范围与内容不一致。** 基础 [`PROMPT.md`](../../deploy/audio-agent-edge/bundle/config/frontend-agent/PROMPT.md) 将 `<assistant_profile>` 限定为名称、人格、关系和表达风格，但当前 M1 [`ASSISTANT.md`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/profile/ASSISTANT.md) 同时包含大量工具路由和执行规则。上下文装配又把整份文件放在 `authority="persona_only"` 标签中，因此这些行为规则不应被视为可靠的工具契约；工具描述和执行层仍是当前有效依据。
- **默认前台 profile 注入不完整。** [启动器](../../deploy/audio-agent-edge/bundle/examples/m1-robot/start.mjs)默认将 `QWEN_AUDIO_AGENT_ASSISTANT_MAX_CHARS` 设为 4500，[上下文装配](../../deploy/audio-agent-edge/bundle/server/src/conversation/frontend-agent-context.mjs)按该上限截取文本。当前 M1 profile 超过 5000 字符，未覆盖默认上限时，尾部开放目标分派、取消任务并停止等专用规则会被截掉。通用任务工具仍会注册，但不能认为整份 M1 交互约定已经注入默认前台；修改 profile 时应检查实际装配结果。
- **靠近工具描述有历史文字。** `m1_approach_caller` 的描述仍有几何预锁和侧移降级的遗留内容。当前执行链以厂家 polar 和 FullPlan 为准，具体见[现行靠近链路](caller-prelock-v2.md)。主动靠近 V2 的前左、正前、前右实机验收仍待完成。

本文记录这些差异，没有调整运行代码。屏幕、声纹等能力的接入条件继续以[功能清单](../reference/agent-capabilities.md)为准。

## 代码入口

| 关注点 | 入口 |
| --- | --- |
| 端侧注册与执行分派 | [main.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs)、[发布补丁](../../deploy/audio-agent-edge/overlays) |
| 工具 schema、结果与动作检查 | [robot-tools.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)、[DashboardClient](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs) |
| 工具提供给模型、调用及结果回送 | [客户端工具适配](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/client-tool-source.mjs)、[ToolCallHandler](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/tool-call-handler.mjs)、[ClientActionPort](../../deploy/audio-agent-edge/bundle/server/src/client/client-action-port.mjs) |
| 后台任务管理与机器人 MCP | [任务工具](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/features/agent-task-tools.mjs)、[backend-mcp.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/backend-mcp.mjs) |
| 靠近结果进入对话 | [approach-lifecycle.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-lifecycle.mjs) |
| 交互风格与分派约定 | [M1 profile](../../deploy/audio-agent-edge/bundle/examples/m1-robot/profile/ASSISTANT.md) |
