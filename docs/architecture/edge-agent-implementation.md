# 端侧语音 Agent 接入层实现

端侧语音 Agent 位于 [`deploy/audio-agent-edge/`](../../deploy/audio-agent-edge/README.md)。其中 `bundle/{server,shared,cli,...}` 是来自 Qwen Audio Agent 上游的运行时快照（基线提交见 [`SOURCE_PROVENANCE.json`](../../deploy/audio-agent-edge/bundle/SOURCE_PROVENANCE.json)），而 **M1 自研接入层**位于 `bundle/examples/m1-robot/`、`overlays/` 以及目录顶层的守护和发布脚本中。

本文说明自研接入层的进程编排、音频/唤醒状态机、工具与 MCP 双入口、讲话轮次与声纹绑定、主动靠近生命周期、屏幕链路，以及构建时补丁如何生效。

## 1. 进程编排与守护链

在机器人生产环境中，端侧 Agent 通过四层脚本拉起并持续守护：

```mermaid
flowchart LR
    SUP["edge-supervisor.py\n单实例 flock 守护"] --> SVC["edge-service.sh\n预检与启停"]
    SVC --> RUN["edge-run.sh\n凭据与环境变量"]
    RUN --> START["start.mjs\n子进程编排"]
    START --> GW["Qwen Gateway\n:18889"]
    START --> CONN["M1 Connector\nmain.mjs"]
    GW -->|"stdio MCP"| BMCP["backend-mcp.mjs\n(m1-robot)"]
    GW -->|"stdio MCP"| IMCP["image-mcp.mjs\n(m1-image)"]
```

- **[`edge-supervisor.py`](../../deploy/audio-agent-edge/edge-supervisor.py)**：纯标准库守护进程，通过 `run/supervisor.lock`（`fcntl.flock`）保证单实例，状态原子写入 `run/supervisor-state.json`。拉起 worker 前先校验 `:8091`、`:8093`（`input.online === true`）、`:8080` 健康检查以及 `dashscope.aliyuncs.com:443` TCP 连通性；稳态下每 15 秒巡检 Gateway `:18889/api/health`（要求 `backend.status == "ready"`）与 `:8093` 至少存在一个活跃 `ws-input-*` 消费者，连续 4 次失败则按指数退避（5s → 60s）重启。`--cleanup-worker` 会核对 `run/agent.boot-id` 与进程组归属后再清理残留进程。
- **[`edge-service.sh`](../../deploy/audio-agent-edge/edge-service.sh) 与 [`edge-run.sh`](../../deploy/audio-agent-edge/edge-run.sh)**：启动前执行 `edge-preflight.mjs`（若 `:8093` 已有其他 `ws-input-*` 占用则拒绝启动，防止与云端调试实例冲突），随后通过 `setsid` 启动 `edge-run.sh`，加载机器人本机 `config/edge-credentials.env` 并 `exec node examples/m1-robot/start.mjs --config examples/m1-robot/m1-robot.config.edge.json --no-build`。
- **[`start.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/start.mjs) 与 [`launcher-config.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/launcher-config.mjs)**：按配置启动可选 SSH 隧道（端侧关闭，本机开发转发 `18080/18091/18093`）、Qwen Gateway（等待 `/readyz` 就绪，最长 120s）和 `main.mjs`。启动 Gateway 时通过 `QWEN_AUDIO_BACKEND_MCP_SERVERS` 注入 `m1-robot` 与 `m1-image` 两个 stdio MCP 服务，并设置前台 profile（`profile/frontend-profile.json` → `ASSISTANT.md`）与 `QWEN_AUDIO_AGENT_ASSISTANT_MAX_CHARS=4500`。任一子进程异常退出时，按逆序 `SIGTERM`（3s 后 `SIGKILL`）收尾。
- **[`instance-lock.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/instance-lock.mjs)**：`main.mjs` 启动时按 `clientInstanceId` 申请互斥锁文件（`wx` 原子创建 + 探活过期 PID），防止同一机器人并发跑两个 Connector。

## 2. 实时语音桥接与唤醒/休眠状态机

[`main.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs) 将 `GatewayClient`、`M1WakeWord`、`M1AudioBridge`、`M1RobotTools`、`SpeakerIdentityBridge`、`VendorEventForwarder`、`ExpressionBridge`、`M1TextDisplay` 和 `AgentStatusReporter` 装配到同一事件循环中。Gateway 断连或被顶替时，Connector 自动取消输出播放、重置动作上下文，并调用 `robotTools.stopActive()` 执行失联停机保护。

### 音频输入输出桥接（[`audio-service-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/audio-service-bridge.mjs)）

- **上行输入**由 `WakeDialogueInputSwitch` 切换。发布包通过 [唤醒补丁](../../deploy/audio-agent-edge/overlays/local-wake-output-preconnect.patch) 连接休眠和唤醒回调。休眠时 `speaker_filter=raw` 的 20 ms PCM 只送本地唤醒词检测器。唤醒后先关闭原始流，再打开 `speaker_filter=selected` 送入 Gateway。重新休眠时反向切换。两条连接均采用 0.5–5 秒断线退避，并上报输入延迟和积压。
- **选定说话人后**，音频服务用 512 ms 窗口和单一的 `0.50` 阈值判断是否放行。正常聆听时窗口带有声源方位，播报期间的近端插话窗口只用于对话。目标未通过时仍发送等长静音，命中后从该窗口起点补送语音。句末身份不参与放行。详见[说话人身份与听取目标](speaker-identity-and-listening.md)。
- **云端话轮**在[端侧配置](../../deploy/audio-agent-edge/bundle/examples/m1-robot/m1-robot.config.edge.json)中使用 `server_vad`。如果云端以 `input_busy` 拒绝启动回复，[实时前台](../../deploy/audio-agent-edge/bundle/server/src/voice/realtime-provider.mjs)对仍在等待并保有请求内容的回复最多重试 3 次。
- **下行输出（`AudioOutputBridge`）**：消费 Gateway 的 `audio.delta`（24 kHz 单声道 PCM16，活动缓冲上限 4.8 MB，最多排队 4 个待播响应）、`audio.done`、`playback.clear` 与 `response.interrupted`。采用**单连接单流**模式连接 `ws://127.0.0.1:8091/ws/audio/output`，把音频服务的 `playback_started / playback_ended / playback_cancelled` 实时回执转发回 Gateway。
  - **预连接（Preconnect）**：唤醒或上一条播报结束仍处于清醒态时，主动打开输出 WS 并发送 `output_prepare`，收到 `output_prepared` 后待命，减少首包出声延迟；进入休眠时主动释放空连接。
  - **双路取消**：收到打断或清空指令时，同时发 WS `audio_cancel` 和带外 HTTP `POST :8091/api/audio/output/cancel`（2s 超时），避免取消指令被缓冲 PCM 阻塞。

### 唤醒与休眠状态机（[`wake-word.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/wake-word.mjs)、[`native-wake-word.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/native-wake-word.mjs)、[`native-wake-word.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/native-wake-word.py)）

- **进程与推理模型**：端侧配置指定 `M1_WAKE_WORD_PYTHON` 时启用 `NativeWakeWordRuntime`，通过 stdio JSON-lines 驱动 `native-wake-word.py`。Python 子进程用 `sherpa_onnx.KeywordSpotter`（int8 zipformer，单线程 CPU）检测唤醒词，每 100 ms 批量送帧，带有背压保护和 5s 卡死看门狗（异常自动重启）。
- **可选本地 ASR 兜底（[`wake_asr.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/wake_asr.py)）**：仅当 `M1_WAKE_ASR_MODEL_DIR` 非空时启动（当前 [`m1-robot.config.edge.json`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/m1-robot.config.edge.json) 未启用，且发布校验脚本显式断言其关闭）。内部实现 20 ms 能量 VAD（`SpeechSegmenter`）+ SenseVoice 离线识别，并限制 ONNX Runtime 内存池与 `malloc_trim(0)`。
- **状态流转**：Gateway 连接后立即进入 `waiting`（向 Gateway 发送 `client.presence.update(sleeping)` 与 `input.mute`）。检测到“你好小麦”后切换至 `waking` → `awake`，发送 `wake` + `input.unmute`，并开启 30 秒指令窗口（`commandWindowUntil`）。应用延迟补丁后，纯唤醒词不再把唤醒词音频回放给云端模型（`replayMs = 0`），仅当本地 ASR 识别到同句后续指令时才回放尾段音频。无语音/播报活动持续 60 秒（`M1_WAKE_WORD_IDLE_MS`）或调用 `m1_sleep` 后回到休眠。

### 厂家事件转发（[`vendor-event-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/vendor-event-bridge.mjs)）

连接 `ws://127.0.0.1:8091/ws/vendor/events`，每 1 秒发心跳。收到 `vendor_audio_event` 时，仅对 `suggested_delivery === 'interrupt'` 且具明确 `event` 与 `summary` 的事件调用 Gateway `client.event.publish`（1s 超时）；发布成功返回 `action: 'agent'` 接管播报，无需打扰返回 `action: 'ignore'`，Gateway 不可用或超时则返回 `action: 'play_vendor'` 交回厂家播报。

## 3. 机器人工具层与前后台双入口

[`M1RobotTools`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs) 统一封装所有机器人工具的定义、参数校验与执行，同时服务前台和后台两个入口：

- **能力发现与准入筛选**：初始化时通过 [`DashboardClient`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs) 拉取 `GET /api/motion/capabilities`，自动筛除 `dashboard_enabled === false`、`interaction === 'hold'` 的通用动作、`requiresConfirmation` 动作以及停止/急停保留 ID，动态生成 `safeActionIds`、`moveDirections`、`sequenceActionIds` 和 `vehicleActionNames`。
- **端侧硬性安全互锁**：`m1_move` 执行前查询 `/api/state/current`，采用 fail-closed 策略——装车状态未知或在车时拒绝原地旋转（`unsupported_in_wheeled_mode`），电量/充电状态未知或在充电时拒绝所有底盘移动（`robot_charging`）；`m1_set_volume` 硬上限 60%（`echo_risk_volume_limit`）。
- **HTTP 客户端防护**：`DashboardClient` 统一处理 `AbortController` 超时、响应字节上限（普通接口 24 KiB，状态与靠近接口放宽至 128–256 KiB）和结构化 `DashboardError` 错误码；视觉查询把 HTTP 503 且 `available === false` 识别为有效观测状态而非崩溃。
- **前台 vs 后台（[`backend-mcp.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/backend-mcp.mjs)）差异**：
  - **前台**注册 `[...wakeWord.definitions(), ...robotTools.definitions()]`，包含 `m1_sleep`、`m1_show_text`、`m1_approach_caller`，以及查询和设置听取目标的专用工具。靠近指令只接受 `m1_approach_caller`，使用当前对话轮次发起请求。旧工具 `m1_approach_person` 返回 `unsupported`。物理动作工具默认标注 `response_on_success: 'if_silent'` 减少重复播报。
  - **后台 MCP（`m1-robot`）**：通过 `definitions({ includeBackgroundTools: true })` 暴露，去掉前台专属的提示前缀和 `m1_show_text`，并新增 `m1_wait_for_motion` 轮询等待物理动作进入终态；其 `SpeakerIdentityBridge` 以 `readOnlyTurnStore: true` 打开，只读前台写入的轮次存储文件，避免多进程写冲突。

## 4. 讲话轮次与声纹身份绑定

[`SpeakerTurnStore`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-turn-store.mjs) 与 [`SpeakerIdentityBridge`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-identity.mjs) 负责把“Gateway 看到的对话轮次”和“`:8093` 声纹服务识别出的说话人片段”精确对齐：

- **双源汇聚与单写持久化**：前台 `main.mjs` 一面监听 Gateway 的 `turn.started` / `transcript.final` / `transcript.discard`（最多保留 200 轮），一面通过 `ws://127.0.0.1:8093/ws/speakers/events` 接收完整话轮身份、档案和注册事件（最多 400 段），原子持久化到 `<stateDir>/m1-speaker-turns.json`（权限 `0600`）。高频 `localized_candidate` 和 provisional 事件不改变该投影，也不会触发整份文件重写。后台 MCP 按需只读加载。
- **按采集时间区间对齐**：匹配时使用语音采集帧号换算的真实区间 `[start, start + (end_seq - start_seq) * 20ms]`（而非模型推理完成时间），在 `[turn.start - 3000ms, turn.end + 250ms]` 窗口内选最近轮次。若当前轮次仍在结算中，`querySpeakerWhenReady()` 锁定提问轮次 ID 并轮询等待最多 2 秒。
- **严格自报姓名绑定**：`m1_bind_speaker_identity` 调用 `isExplicitSpeakerName()` 过滤引述、转述、假设句与问句，只接受第一人称明确自报姓名（如“我叫小明”）；`bindingEvidence()` 要求该轮次音频与声纹片段严格重叠、不与其他轮次交叉、零播报帧且无多说话人冲突，随后用 `sha256([sessionId, sourceId, name])` 生成确定性 `claim_id` 提交 `POST :8093/api/speakers/identity/bind`。
- **听取目标与话轮身份分离**：`m1_get_listening_target` / `m1_set_listening_target` 读写持续生效的“只听并面向”目标；`m1_get_speaker` 只查询一个具体语音轮次。音频门控、转头和档案管理的完整数据流见[说话人身份与听取目标](speaker-identity-and-listening.md)。

## 5. 主动靠近的三入口收敛与终态回注

为降低“过来”指令的响应延迟并防止重复下发，主动靠近在端侧设计了**三条入口收敛到同一幂等任务**，并由独立观察器回注终态：

1. **前台工具调用（`m1_approach_caller`）**：通过 [`ApproachToolContext`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-context.mjs) 绑定本轮上下文，后台启动 `#callerJob` 并**立即返回 `status: 'searching'`**，不阻塞实时对话。
2. **Gateway 转写确定性兜底（[`ApproachIntentBridge`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-intent.mjs)）**：监听用户 `transcript.final`，命中“过来 / 靠近我”等肯定意图后等待 250 ms（给模型留出调工具窗口）；若模型已调 `m1_approach_caller` 则延长为 3 秒幂等兜底，确保不漏单。
3. **本地 ASR 快路径（仅在启用本地 SenseVoice 时生效）**：唤醒后 30 秒内由 `wake_asr.py` 直接发出 `intent: 'approach'`，汇入当前轮次或单飞 `localApproachJob`。

- **轮次级去重**：`callerJobs` 按 `turnId` 合并并发调用；`#startCallerApproach()` 使用 `approach-<sha256(sessionId, 'caller-turn:' + turnId)>` 作为 `clientRequestId` 并缓存 Promise，避免不同入口并发请求 Dashboard 产生 409 冲突。
- **终态观察与回注（[`ApproachLifecycle`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-lifecycle.mjs)）**：启动阶段每 250 ms 轮询 `GET /api/approach/status?operation_id=...`（最长 10s），随后后台每 ≥500 ms 持续监督（总时限 90s）。一旦进入 `arrived / blocked / cancelled / failed / stop_unconfirmed` 之一，格式化明确中文播报文案，通过 `client.event.publish`（`delivery_hint: 'respond'`）主动送回实时对话，发送遇瞬时失败时自动重试且不伪造终态。

## 6. 屏幕、文字渲染与图片生成链路

- **自动表情状态机（[`ExpressionBridge`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/expression-bridge.mjs)）**：异步投影当前交互状态并每 2 秒续租（`lease_ms: 6000`），不阻塞音频或工具。状态优先级为：`sleeping > speaking（以物理播放回执为准）> thinking（音频准备中）> listening > thinking（唤醒预连接保持/执行前台工具）> offline > idle`，并截取助手首句完整回复供视觉侧分析表情。
- **文字排版与渲染（[`text-renderer.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-renderer.mjs)）**：按 296×240 像素与宽窄字符宽度自动换行，必要时将字号从设定值（16–40）下调至 16 并截断补 `…`，调用 `ffmpeg drawtext` 生成 PNG。
- **ROS LCD 接管与恢复（[`display-text-worker.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-text-worker.py)、[`display-generated-image.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-generated-image.py)）**：通过 `ffmpeg` 旋转并缩放为 240×296 原始 NV12；先检测 `/lcd/video/nv12` 订阅者与竞争发布者、监听厂家高优先级 `/emoji/index` 集合 `{53,54,56,57,60,61,63,64}`，调用 `/lcd_disable` 后每 0.5 秒发布一帧持续 5–120 秒，结束时在 `finally` 中调用 `/lcd_enable` 并恢复先前表情。前台 [`M1TextDisplay`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-display.mjs) 复用常驻 `display-text-worker.py`；后台 [`image-mcp.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-mcp.mjs)（`m1-image`）通过 [`ImageGenerator`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-generation.mjs) 调用 DashScope 生图并按次拉起 `display-generated-image.py`。
- **部署与并发**
  1. 视觉服务通过 `GET/POST /api/expression` 读取和更新表情，由 `ExpressionService` 通过 `/emoji/index` 驱动厂家 LCD。`ExpressionBridge` 在端侧默认直连 `127.0.0.1:8092`，也可用 `M1_EXPRESSION_ORIGIN` 指定地址。两个 Python 显示脚本查询本机 8092 上的表情状态以检查屏幕占用。[部署检查](../deployment/robot.md#4-发布-agent)
  2. `text-renderer.mjs` 默认读取 `examples/m1-robot/assets/NotoSansCJKsc-Regular.otf`，打包时随字体附带 OFL 许可。`M1_DISPLAY_FONT` 可覆盖字体路径。
  3. 前台 `M1TextDisplay` 与后台 `image-mcp.mjs` 各自持有进程内忙锁，跨进程并发上屏目前依赖 Python 侧对 `/lcd/video/nv12` 的冲突检测。

## 7. 构建时 `overlays/` 补丁说明

[`sync-edge.ps1`](../../deploy/audio-agent-edge/sync-edge.ps1) 打包时会先复制基础 `bundle/`，再按顺序执行 `git apply` 应用 [`overlays/`](../../deploy/audio-agent-edge/overlays) 中的 7 个补丁，最后覆盖仓库维护的 M1 核心文件（并将上游 `server/src/client/client-action-port.mjs` 的工具动作默认超时从 5s 放宽至 28s）：

| 补丁文件 | 目标文件 | 实现改动与目的 |
| --- | --- | --- |
| [`m1-main-approach-lifecycle.patch`](../../deploy/audio-agent-edge/overlays/m1-main-approach-lifecycle.patch) | `main.mjs` | 接入 `publishApproachEvent` 与 `ApproachIntentBridge`，把靠近终态与转写兜底接到 Gateway 事件流 |
| [`wake-latency.patch`](../../deploy/audio-agent-edge/overlays/wake-latency.patch) | `wake-word.mjs`、`wake_asr.py`、`server/.../realtime-session-runtime.mjs` | 禁止把纯唤醒词回放给云端模型（`replayMs=0`）、为同句命令估算尾段回放时长，并在休眠期预热云端 Realtime WS 连接 |
| [`local-approach-command.patch`](../../deploy/audio-agent-edge/overlays/local-approach-command.patch) | `native-wake-word.mjs`、`wake-word.mjs`、`wake_asr.py`、`main.mjs` | 在本地 ASR 中识别“过来”肯定句，唤醒后 30 秒内直通 `robotTools.approachVisibleCaller()` |
| [`local-approach-audio-feed.patch`](../../deploy/audio-agent-edge/overlays/local-approach-audio-feed.patch) | `wake-word.mjs` | 唤醒后 30 秒且未播报期间，把 PCM 并行送入本地唤醒运行时，使上述本地靠近意图生效 |
| [`wake-word-name.patch`](../../deploy/audio-agent-edge/overlays/wake-word-name.patch) | `wake-word.mjs`、`wake_asr.py` | 将唤醒词从混合中英文 `你好M1` 切换为纯中文 `你好小麦` 及对应拼音串 |
| [`local-wake-output-preconnect.patch`](../../deploy/audio-agent-edge/overlays/local-wake-output-preconnect.patch) | `main.mjs` | 唤醒时触发 `output.preconnect('wake')`，休眠时释放空闲输出预连接 |
| [`local-wake-expression-loading.patch`](../../deploy/audio-agent-edge/overlays/local-wake-expression-loading.patch) | `main.mjs` | 把音频输出预连接/连接中状态送入 `ExpressionBridge` 呈现加载表情 |

## 8. 核心文件速查

| 关注点 | 文件 |
| --- | --- |
| 守护、预检与打包 | [`edge-supervisor.py`](../../deploy/audio-agent-edge/edge-supervisor.py)、[`edge-service.sh`](../../deploy/audio-agent-edge/edge-service.sh)、[`edge-run.sh`](../../deploy/audio-agent-edge/edge-run.sh)、[`sync-edge.ps1`](../../deploy/audio-agent-edge/sync-edge.ps1) |
| 启动与主循环 | [`start.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/start.mjs)、[`launcher-config.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/launcher-config.mjs)、[`main.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs)、[`instance-lock.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/instance-lock.mjs) |
| 音频、唤醒与厂家事件 | [`audio-service-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/audio-service-bridge.mjs)、[`wake-word.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/wake-word.mjs)、[`native-wake-word.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/native-wake-word.mjs)、[`native-wake-word.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/native-wake-word.py)、[`vendor-event-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/vendor-event-bridge.mjs) |
| 工具与后台 MCP | [`robot-tools.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)、[`dashboard-client.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs)、[`backend-mcp.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/backend-mcp.mjs) |
| 声纹与轮次 | [`speaker-turn-store.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-turn-store.mjs)、[`speaker-identity.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-identity.mjs) |
| 靠近调度与终态 | [`approach-context.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-context.mjs)、[`approach-intent.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-intent.mjs)、[`approach-lifecycle.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-lifecycle.mjs) |
| 屏幕与绘图 | [`expression-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/expression-bridge.mjs)、[`text-renderer.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-renderer.mjs)、[`text-display.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-display.mjs)、[`image-mcp.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-mcp.mjs)、[`image-generation.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-generation.mjs) |
