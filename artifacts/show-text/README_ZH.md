# Zeroth M1 机器人集成

从零部署请先阅读仓库根 [总手册](../../README.md)。本页保留开发机启动与组件接口说明；默认部署方案为根手册中的端侧 Gateway/Connector。

本目录是 `feat/m1-robot` 分支的完整 M1 集成入口。它同时包含语音 Agent
连接器、机器人音频网关、状态与运动控制 Dashboard、视觉能力网关、部署脚本以及
实机接口调查文档。使用者只需克隆这一个分支，不需要再从其他仓库拼装代码。

## 组件

### 唤醒检测可靠性与验收

唤醒进程异常退出、初始化超时或待处理音频超过 5 秒无进展时，Connector 会退避重启检测器。替换进程就绪后自动清除故障状态，恢复检测；停止服务会取消重试。快速路径仍使用本地 KWS 模型和 0.25 阈值，兼容英文 M 与中文“艾姆”的发音。另有独立的本地 SenseVoice int8 语音识别路径：20 ms 分帧和自适应能量 VAD 分段后识别完整语音，只有同时出现“你好”和完整机器人名称才唤醒。该路径不依赖 KWS 命中，待机音频只在内存中处理，不上传云端或落盘。ASR 与 KWS 分开运行，最多缓存一个待识别片段；休眠/重连时丢弃旧轮次结果，超过 5 秒的结果不触发唤醒。

端侧配置 `M1_WAKE_ASR_MODEL_DIR=/userdata/developer/audio-agent/data/cache/models/wake-asr/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17`。首次部署前，使用现有音频 Python 环境运行 `install-wake-asr-model.py --root /userdata/developer/audio-agent/data/cache/models/wake-asr`；它下载并校验固定 SHA256 的官方模型，仅安装 int8 模型、词表和许可证。已下载归档可通过 `--archive PATH` 离线安装。模型约 228 MiB；使用 `wake-asr-onnxruntime.conf` 关闭推理内存缓存及权重预打包副本，解码后释放临时内存；实机测试识别进程峰值内存约 340 MiB，短语识别约 1.8–2.1 秒，硬件负载会影响结果。

`m1-connector.log` 的 `wake_word.detector` 事件包含 `fallbackReady`、`fallbackError`、`fallbackCalls`、`asrDetections` 和 `kwsDetections`；`wake_word.detected.source` 区分 `local_asr`/`kws`。保留最多 6 秒音频供较慢路径使用，实际唤醒只回放短语及推理等待所需部分，快速路径不固定回放全部 6 秒。


所有麦克风采样均由用户主动运行交互式脚本，每条确认开始、人工标注并选择保留；Agent 不自动录音，也不在聊天中要求用户说话。Windows 可运行 `powershell -ExecutionPolicy Bypass -File examples/m1-robot/audio_service/scripts/collect-wake-dataset.ps1 -Evaluate`。校准数据使用 `-Split calibration`，最终另采独立 `validation` 数据。

`evaluate-wake-word.py` 只离线读取 WAV 和人工标签，不打开麦克风；通过 `--asr-model PATH` 同时评估 KWS 与本地 ASR 分段识别，交互式脚本的 `-Evaluate` 已启用此项。验收至少需要各 10 条独立正、反样本，同时要求 accuracy > 0.90、正样本召回率 > 0.90、误触发率 < 0.10；报告保存在数据集的 `evaluation.json`。合成音频、故障恢复单测及单侧样本不作为实录准确率达标证据；结果只适用于本数据集覆盖的说话人和环境。

### 屏幕表情

后台绘图工具 `m1_draw_image(prompt, display=true, duration_seconds=30)` 通过百炼 `qwen-image-2.0-pro` 生成 512×512 图片，保存到运行数据目录 `generated-images/`。默认用厂商 `/lcd/video/nv12` 通道显示 30 秒，再恢复当前表情。普通视频发布者或厂商状态占用屏幕时不会抢占。返回分别包含 `generated` 与 `display.state`，`submitted` 只代表已发送图像帧。

`m1_show_text(text, duration_seconds=30, font_size=30, text_color="#FFFFFF", background_color="#101820")` 在机器人本地将中英文排版成 296×240 图片，自动换行并在内容较多时缩小字号，再复用相同的屏幕显示与方向补偿链路。文字图像保存在 `generated-images/`，结束后恢复当前表情。

生图 MCP 使用 `M1_IMAGE_API_KEY`，默认复用启动环境的 `OPENAI_API_KEY`/Realtime 凭据；可用 `M1_IMAGE_MODEL`、`M1_IMAGE_ENDPOINT` 指定自己的百炼模型和地域地址。API Key 保留在私有环境中。端侧显示复用已有 ffmpeg 与视觉服务 Python（缺省回退到 Dashboard venv）的 rclpy 环境，不新建 Python 环境。

Qwen Code 的 edge 入口保留文件名 `qwen-bare.sh`，实际使用独立 `QWEN_HOME=/userdata/developer/audio-agent/data/qwen-home`，并显式传入 `--auth-type openai`、模型及 API 地址。密钥仍通过环境传递。该版本的 bare 模式会过滤动态 MCP，因此入口不启用 bare。服务初始化成功仅说明 ACP 进程在线；验收还需实际后台任务成功，不能用健康检查替代认证验证。

屏幕视觉输出归属 `vision_service`（8092）：`GET /api/expression` 返回状态、最近决策、ROS 发布/观察索引及表情目录；`POST /api/expression` 接收 Connector 的租约快照和首句分析任务。Dashboard 保留同名代理接口，自己不再运行表情控制器。

Connector 监听交互事件和实际播放回执，旁路发送回答的首个完整短句及用户原话。视觉服务使用独立后台线程调用 decision-model-preview，一次判断情绪与强度；语音不等待 HTTP、模型判断或动画。任务按响应去重，等待队列只保留最新项，旧轮次、打断和过晚结果失效，心跳不会覆盖已判出的情绪。前台不再注册表情工具。

支持 neutral=0、warm=46、happy=39、excited=48、confused=51、caring/love=47、wink=29、laugh=33、sad=40、angry=41、surprised=45、reject=38。思考=43、睡眠=2；厂商异常提示优先。强烈负向表情仅用于明确请求或角色扮演。

决策地址由 `vision_service/config/service.json` 的 `expression.endpoint` 配置。凭据在机器人 `/userdata/vision_service/config/decision.env` 中以 `DASHSCOPE_API_KEY` 保存，权限 600，不放进代码或发布包。机器人 Python 若使用独立证书配置，先执行 `bash /userdata/vision_service/scripts/prepare_expression_ca.sh` 生成可信 CA 文件，保持 HTTPS 证书验证开启。云端 Connector 可通过 Dashboard 代理；也可设置 `M1_EXPRESSION_ORIGIN` 直连视觉服务。

| 组件 | 目录 | 作用 |
| --- | --- | --- |
| M1 Agent Connector | 当前目录 | 在 `audio_service`、Dashboard 与 qwen-audio-agent Gateway 之间转发音频、事件、状态和工具调用 |
| audio_service | [`audio_service/`](../../audio_service/) | 麦克风 PCM 输入、实时播放、TTS、播放仲裁及音频健康状态 |
| Dashboard | [`dashboard/`](../../dashboard/) | ROS 状态、运动控制、传感器、音视频与 Agent 状态面板 |
| vision_service | [`vision_service/`](../../vision_service/) | 视觉 Processor、检测结果归一化、状态与 WebSocket 输出 |
| 部署文件 | [`deploy/`](../../deploy/) | 机器人启动脚本与厂商服务补丁 |
| 调查文档 | [`docs/`](../../docs/) | 控制接口、动作验证、厂商控制台 API 与集成记录 |

运行架构：

```text
机器人麦克风 / media_audio
          │
          ▼
audio_service /ws/audio/input ──PCM16/16k──► M1 Connector ──GCP──► Gateway
audio_service /ws/audio/output ◄──PCM16/24k── M1 Connector ◄─audio.delta─ Gateway
Dashboard HTTP API             ◄──client tools── M1 Connector ◄────────── Gateway
Dashboard HTTP API             ◄────M1 MCP tools──── 后台 Agent ◄──────── Gateway
Dashboard Agent heartbeat      ◄──status/2s───── M1 Connector ──health──► Gateway
vision_service                 ◄────────Dashboard / Agent tools──────────►
```

连接器不直接访问 ALSA、声卡或 ROS。麦克风采集、分帧、扬声器转换、播放仲裁和
`/audio/speaker_pcm` 发布均由 `audio_service` 负责；运动控制和状态门控由 Dashboard
负责；视觉 Processor 生命周期由 `vision_service` 负责。

## 获取代码

```bash
git clone --branch feat/m1-robot --single-branch \
  git@github.com:zh-qian2004/qwen-audio-agent.git
cd qwen-audio-agent
npm ci
```

Node.js 版本须满足仓库根目录要求。模型 API Key、SSH 私钥和机器人密码不得写入仓库；
请使用 Gateway 的环境变量、本机 SSH agent 或只读权限的本地配置文件。

## 前置条件

- 机器人上的 `audio_service` 已监听 `127.0.0.1:8091`，独立音频输入与声纹服务已监听
  `127.0.0.1:8093`。
- Dashboard 已监听 `127.0.0.1:8080`。
- 需要视觉工具时，`vision_service` 已按其 README 启动。
- Gateway 已配置可用的 Realtime Voice Frontend。
- 开发机可通过 SSH 公钥认证访问机器人。

三个机器人服务各自保持独立项目边界，部署时建议使用：

```text
/userdata/audio_service
/userdata/developer/dashboard
/userdata/developer/vision_service
```

详细依赖、配置和实机启动方式分别见各组件 README。根文件系统为只读时，运行状态、
日志、虚拟环境和模型缓存都必须写入 `/userdata`。

## 一键启动 Agent

默认配置位于 `examples/m1-robot/m1-robot.config.json`，连接当前热点网络中的 M1，
建立 `8091`、`8093`、`8080` 的 SSH 转发，并启动本地 Gateway 与 Connector：

```powershell
npm run start:m1-robot
```

启动器会：

1. 检查 `audio_service` 和 Dashboard，需要时建立 SSH 隧道。
2. 构建并启动本地 Gateway，或复用 profile 为 `m1-robot` 的现有 Gateway。
3. 等待 Gateway 就绪后启动 M1 Connector。
4. 把 M1 MCP 注入后台 Agent，使开放任务能够持续调用机器人原子工具。
5. 每 2 秒向 Dashboard 上报 Gateway、前台模型、后台 Agent 和音频桥状态。
6. 在托管进程退出或收到 `Ctrl+C` 时清理本次创建的进程。

机器地址、SSH key、端口或模型环境不同的使用者，应复制本地配置：

```powershell
Copy-Item examples/m1-robot/m1-robot.config.json `
  examples/m1-robot/m1-robot.config.local.json
npm run start:m1-robot -- --config examples/m1-robot/m1-robot.config.local.json
```

`m1-robot.config.local.json` 已被 Git 忽略。只检查配置而不启动：

```powershell
npm run start:m1-robot -- --dry-run
```

Web 资源已经构建时可以跳过构建：

```powershell
npm run start:m1-robot -- --no-build
```

### 分步启动

```powershell
$env:QWEN_AUDIO_FRONTEND_PROFILE="examples/m1-robot/profile/frontend-profile.json"
npm run gateway
```

另开终端，按 `.env.example` 设置连接参数后运行：

```powershell
npm run example:m1-robot
```

如果 Gateway 运行在远程设备，而机器人服务只监听回环地址，可以使用 SSH 或
Tailscale 隧道转发 `8091`、`8093` 和 `8080`。长期部署可把 Connector 与 Gateway 部署在
机器人 `/userdata`，直接访问本机服务并仅向云端模型建立出站连接。

## Agent 工具

- `m1_get_state`
- `m1_get_motion_status`
- `m1_get_vision_status`
- `m1_locate_people`
- `m1_locate_sound`
- `m1_get_speaker`
- `m1_manage_speaker`
- `m1_list_actions`
- `m1_execute_action`
- `m1_move`
- `m1_stop`
- `m1_emergency_stop`
- `m1_set_volume`

后台 Agent 还会获得 `m1_wait_for_motion`。它按 `operation_id` 等待动作进入终态，防止
后台在物理动作尚未完成时提前进行下一次观察或控制。这个等待工具不暴露给实时前台，
避免占用语音模型的实时响应通道。

动作目录由 Connector 启动时从 Dashboard 发现。`m1_execute_action` 只暴露已启用、
非 hold、无需额外确认的动作；方向运动统一由 `m1_move` 提交，计时和自动停止由
Dashboard 持有。

Connector 常驻订阅 `/ws/speakers/events`，声纹结果和转写存入后台逐轮记录，不向实时
模型注入额外文本。`m1_get_speaker` 支持 current、previous、turn_id 和 search 查询，
返回 verified、unknown、pending 或 unavailable；后台 Agent 读取同一份记录。
缺少证据时不继承上一位身份，历史发言查询不以当前提问者身份代替。记录按 session
隔离，最多保存 200 轮，位于 stateDirectory 下的 `m1-speaker-turns.json`。

声纹管理收敛为 `m1_manage_speaker`。注册开始后，audio_service 从多个合格片段累计有效
人声并自动完成，不再把 finish/status 等底层接口暴露给模型。注册数据由机器人
audio_service 管理，Harness 不接收或保存声纹向量和原始注册 PCM；阈值、过滤原因和
推理时延等诊断信息由 Dashboard/服务状态接口查看。

运动命令返回 `operation_id`、`execution_state` 和 `completion_confirmed`。厂商 HTTP
受理不等于物理动作已经完成；`completion_confirmed=false` 时必须通过
`m1_get_motion_status` 继续观察 ROS 反馈。

## 开放任务

“找人”“移动直到看见人”“巡视并报告异常”等请求由实时前台通过现有
`spawn_thinking` 交给后台 Agent。后台不调用预定义的 `find_person` 工作流，而是使用
通用闭环：

```text
观察状态/视觉 → 选择一个有限动作 → 等待该 operation_id 结束 → 再观察 → 重规划
```

后台 MCP 与前台 Connector 复用同一套 `M1RobotTools` 和 Dashboard 安全门控。每次移动
仍受 Dashboard 的有限时长和自动停止保护；后台只有在视觉或状态证据确认目标后才能
报告成功。用户可通过现有任务工具查询、调整或取消后台任务，取消物理任务时前台同时
调用 `m1_stop`。

一键启动器只会把 MCP 注入它新启动的 Gateway。若复用已经运行的 Gateway，需要先
重启该 Gateway，才能让新的后台 Session 获得 M1 工具。分步启动时可通过
`QWEN_AUDIO_BACKEND_MCP_SERVERS` 传入同等的 stdio MCP 描述。

## 音频行为

`M1_HALF_DUPLEX=0` 时启用全双工。Connector 同时连接：

- `/ws/audio/input`：麦克风 PCM 输入；
- `/ws/audio/output`：Agent 实时音频输出；
- `/ws/speakers/events`：说话人识别结果，仅在 Connector 内缓存供工具查询；
- `/ws/vendor/events`：厂商事件与安全提示；
- 音频取消接口：打断时停止旧播放并释放仲裁租约。

`playback.started`、`playback.ended` 和 `playback.cancelled` 均以 `audio_service`
真实播放事件为准。普通厂商提示默认只记日志，明确的 interrupt 安全事件才会进入
Agent；Gateway 不可用时恢复原厂安全提示。

Connector 的时延遥测写入 qwen-audio-agent 状态目录中的 `logs/m1-connector.log`，
包括采集、跨设备传输、模型首包、输出就绪和真实播放回执等阶段。

## 测试

Agent Connector：

```bash
npm run test:m1-robot
npm run lint:m1-robot
```

机器人服务使用 Python 3.10+，在本目录执行：

```bash
python -m pytest audio_service/tests
python -m pytest dashboard/tests
python -m pytest vision_service/tests
```

实机测试前应先确认机器人没有处于人员靠近、边缘、楼梯、运输或维护状态。动作是否
完成必须以 Dashboard 的 ROS 观测为准。

## 配置与数据安全

仓库只保存配置模板，不保存以下内容：

- DashScope 或后台模型 API Key；
- SSH 私钥、机器人密码和访问令牌；
- `m1-robot.config.local.json`；
- 日志、录音、缓存、备份和机器人运行数据；
- Python 虚拟环境、`node_modules` 和构建输出。

发现密钥被误提交时，应先吊销密钥，再从 Git 历史中清除，不能只做一次普通删除提交。

## 本地唤醒词：你好 M1

语音待机期间屏幕保持睡觉表情；启动等待唤醒、语音休眠和空闲休眠均生效。说“你好 M1”后恢复正常交互表情。延迟到达的工具完成、播放回执和旧回复不会覆盖休眠表情；表情更新异步执行，不阻塞收音与播放。

语音休眠：说“进入休眠”“先别听了”“语音待机”或“休息一下”，前台调用 `m1_sleep` 后立即停止转发麦克风、取消当前 Agent 播放并保持安静。再次说“你好 M1”即可继续。该工具在启用唤醒词时注册，不取消后台任务或改变运动状态；运动停止使用 `m1_stop`。检测器未就绪时工具返回失败，避免进入无法语音唤醒的状态。

M1 Connector 默认启动后等待“你好 M1”。M 按英文字母读，1 可读中文“一”或英文 one。
唤醒后保持全双工连续对话；空闲 60 秒、当前对话与扬声器播放结束后重新等待唤醒。
本地检测在独立进程中运行，不需要前后台模型或工具调用判断关键词。机器人端复用 audio_service Python 环境的原生 sherpa-onnx；开发机可使用 `shared/wake-word/` 的 WASM Worker。实机发现 WASM 持续收音时会落后并丢帧，端侧使用原生后端。
休眠使用 `client.presence.update`；唤醒依次发送 `wake`、`input.unmute`，两者走同一个语音事件队列。不能用异步排队的 presence active 替代 `wake`，否则 unmute 可能先执行并跳过模型连接。保留已有会话。

配置在启动 JSON 的 `connector.environment`，也可直接启动 Connector 时设置环境变量：

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `M1_WAKE_WORD_ENABLED` | `1` | `0` 恢复持续收音模式；修改后重启 Connector |
| `M1_WAKE_WORD_PYTHON` | 端侧为 `/userdata/audio_service/.venv/bin/python` | 原生 sherpa-onnx 所在 Python；不设置则使用 Node WASM |
| `M1_WAKE_WORD_IDLE_MS` | `60000` | 连续交互结束后的空闲时间，`0` 关闭自动休眠 |
| `M1_WAKE_WORD_THRESHOLD` | `0.25` | 检测阈值，范围 `(0, 1]`；降低更易唤醒，也可能增加误触发 |
| `M1_WAKE_WORD_MODEL_DIR` | 运行缓存下 `models/wake-word` | 预置模型或下载缓存；端侧位于 `/userdata/developer/audio-agent/data/cache/models/wake-word` |

首次启动会下载约 33 MB 官方模型并检查 SHA256。离线设备可预置同名模型目录，包含模型管理器列出的 ONNX、tokens.txt 和 keywords.txt 文件。
模型未就绪或加载失败时保持音频门控，并在 Dashboard Agent 状态及 Connector 日志显示原因；排障时可设置 `M1_WAKE_WORD_ENABLED=0`。
等待期间麦克风 PCM 只送本地检测器，不转发给 Qwen；现有 audio_service 的其他消费者（如后台声纹）仍按其配置运行。
休眠时保留最多 800 ms 音频；命中后等待前台模型连接期间最多保留 4 秒，以衔接紧随关键词的指令。关键词可能出现在首句转写中，远场识别率与同句衔接效果需要实机校准。
播放时保持原全双工打断方式；休眠不会取消后台任务。检测不是声纹认证，任何人说出关键词均可唤醒。

轻量验收：普通说话保持等待 → “你好 M1”激活 → 连续两轮无需再次唤醒 → 说话中打断 → 空闲后恢复等待。
再测试“你好 M1，今天星期几”、英文 M one、网络重连、模型缺失和播放回声；以日志 `wake_word.detected` 和 `wake_word.sleep` 对齐时间。
