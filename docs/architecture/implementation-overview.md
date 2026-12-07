# 系统架构、代码边界与阅读导览

本仓库包含运行在 M1 机器人上的端侧语音 Agent 与配套服务。为了让新接手的开发者快速分清**哪些代码来自上游框架、哪些是我们自研实现、哪些依赖厂家或第三方能力**，并按清晰路径阅读源码，本文提供全局架构、代码边界与端到端阅读路线；四个自研子系统的内部机制分别在对应的实现文档中展开。

## 代码来源与边界

仓库代码按来源分为三层，阅读和修改时应先明确边界：

| 层次 | 涵盖内容 | 所在位置 | 说明 |
| --- | --- | --- | --- |
| **上游框架复用** | Qwen Audio Agent 的 Gateway、实时语音会话、前后台任务编排、网页检索、提醒/清单与通用工具框架 | `deploy/audio-agent-edge/bundle/{server,shared,cli,config,scripts,web}/` | 基线提交记录在 [`SOURCE_PROVENANCE.json`](../../deploy/audio-agent-edge/bundle/SOURCE_PROVENANCE.json)；其中少量通用文件在构建时由 `overlays/` 或打包脚本覆盖（见端侧实现文档） |
| **本项目自研** | M1 语音接入与工具层、构建补丁与守护脚本；音频三进程服务（含域桥、双讲抑制、声纹、声源）；视觉结果与短时跟踪服务；Dashboard 状态聚合、安全运动控制、靠近监督与声源转头 | `deploy/audio-agent-edge/bundle/examples/m1-robot/`、`deploy/audio-agent-edge/overlays/`、`audio_service/`、`vision_service/`、`dashboard/` | 本文及四篇子系统实现文档的重点说明对象 |
| **厂家与第三方能力** | 厂家 ROS 2 中间件、`media_audio`（ROS Domain 43）、`utils_webctl_plugin`（:12321）、人员检测模型与 FullPlan/HeadOnly/Navigation 行为树、LCD 服务；第三方 sherpa-onnx / CAM++ / ffmpeg / 云端对话与生图模型 | 机器人系统环境（`/middleware/humble`、`/app/joyin`）与配置的云端模型服务 | 本仓库只负责桥接、调度、状态观测、安全监督与结果整理，不重新实现厂家底层规划或第三方模型 |

按功能板块划分，四大板块的来源对照如下：

| 板块 | Qwen Audio Agent 上游能力 | 本项目自研实现 | 厂家 / 第三方能力 |
| --- | --- | --- | --- |
| **语音** | 实时流式对话、插话打断、通用唤醒与休眠机制 | 麦克风/扬声器三进程桥接、ROS 域隔离与厂家提示音拦截、本地唤醒适配与预连接、双讲回声抑制、讲话轮次存储、声纹识别与自学习、声源定位与校准 | 厂家 `media_audio`、可选 `libduerwen_wakeup_DOA.so`；sherpa-onnx（KWS / SenseVoice / CAM++）、X5 BPU `libdnn.so`、云端实时语音与 TTS 模型 |
| **视频** | 通用工具调用框架 | 零拷贝相机头订阅与 `img_sub.log` 采集时间锚定、人体检测解析与脱敏、无依赖短时多目标跟踪、`ResultBus` 分发与查询工具 | 厂家多任务检测模型与 `/vision/multitask_result`、`/camera/image_nv12` |
| **运动** | 前台工具调用与后台开放任务框架 | 动作目录与安全互锁、底座控制权仲裁、观测确认与动作序列、主动靠近三入口去重/生命周期监督/独立双路停车、声源转头与头部控制仲裁 | 厂家 `utils_webctl_plugin`、ROS 2 控制话题、`/start_to_audio_track`（FullPlan）、`/start_to_control_head`（HeadOnly）、`/start_to_navigation` |
| **其他交互** | `web_search`、`fetch_url`、`spawn_thinking`、任务管理、时间、提醒、清单、可选记忆/知识库 | Dashboard 网页与状态聚合、`m1-robot` / `m1-image` MCP、文字排版渲染与 LCD 显示 worker、表情状态机、端侧发布与守护脚本 | 厂家 `/lcd/video/nv12` 与 `/emoji/index`、ffmpeg、DashScope 文生图与 Qwen Code 后台模型 |

## 进程拓扑与本机通信全景

在机器人上，系统由 **6 个本机常驻进程** 协作运行，全部 HTTP/WebSocket 接口仅绑定 `127.0.0.1`，另通过 **2 条内部 UDP 通道** 和 **2 个 ROS 2 域（Domain 0 与 Domain 43）** 隔离实时负载与厂家服务：

```mermaid
flowchart TB
    subgraph EdgeAgent["端侧语音 Agent (deploy/audio-agent-edge)"]
        SUP["edge-supervisor.py\n守护与健康检查"] --> START["start.mjs\n进程编排"]
        START --> GW["Qwen Gateway\n127.0.0.1:18889"]
        START --> CONN["M1 Connector\nmain.mjs"]
        GW <-->|"stdio MCP"| BMCP["backend-mcp.mjs\n(m1-robot)"]
        GW <-->|"stdio MCP"| IMCP["image-mcp.mjs\n(m1-image)"]
        CONN <-->|"WS /api/realtime"| GW
    end

    subgraph AudioSvc["音频服务 (audio_service)"]
        AOUT["main.py :8091\n输出仲裁 / TTS / 域桥 / 厂家事件"]
        AIN["input_main.py :8093\n采集分发 / 双讲抑制 / 声纹"]
        ALOC["localization_main.py :8095\nALSA dsnoop 声源定位"]
        AOUT -->|"UDP :19094 回声参考"| AIN
        ALOC -.->|"UDP :8096 共享窗口"| AIN
    end

    subgraph VisionSvc["视觉服务 (vision_service)"]
        VIS["main.py :8092\n人体检测与短时跟踪"]
    end

    subgraph DashSvc["Dashboard (dashboard)"]
        DASH["main.py :8080\n状态聚合 / 动作与靠近控制 / 声源转头"]
    end

    subgraph Vendor["厂家服务与硬件"]
        MA["media_audio\n(ROS Domain 43)"]
        ROS0["厂家 ROS 2 节点\n(ROS Domain 0)"]
        WEBCTL["utils_webctl_plugin\n127.0.0.1:12321"]
    end

    CONN <-->|"WS :8093 输入与声纹"| AIN
    CONN <-->|"WS :8091 输出与厂家事件"| AOUT
    CONN <-->|"HTTP :8080 工具与心跳"| DASH
    BMCP -->|"HTTP :8080 / :8093"| DASH
    DASH <-->|"HTTP/WS"| AOUT
    DASH <-->|"HTTP/WS"| AIN
    DASH <-->|"HTTP"| ALOC
    DASH <-->|"HTTP"| VIS
    DASH <-->|"HTTP :12321"| WEBCTL
    DASH <-->|"ROS Domain 0"| ROS0
    VIS <-->|"ROS Domain 0"| ROS0
    AOUT <-->|"ROS Domain 43 ↔ 0"| MA
    AIN <-->|"ROS Domain 0"| ROS0
```

### 端口与内部通道速查

| 通道 | 所属进程 | 协议 | 用途 |
| --- | --- | --- | --- |
| `127.0.0.1:18889` | Qwen Gateway（本地调试默认 `18888`） | HTTP / WS | 实时语音会话、工具注册与分派、`/readyz` 与 `/api/health` |
| `127.0.0.1:8080` | `dashboard/src/main.py` | HTTP / WS | 状态页、`/ws/state`、运动/动作/靠近/头部/音量与服务代理 |
| `127.0.0.1:8091` | `audio_service/src/main.py` | HTTP / WS | 实时播放流、TTS 队列、播放仲裁、厂家事件桥、ROS Domain 43 域桥 |
| `127.0.0.1:8092` | `vision_service/src/main.py` | HTTP / WS | 人员检测、短时 `track_id` 轨迹、源调试快照、`/ws/vision/events` |
| `127.0.0.1:8093` | `audio_service/src/input_main.py` | HTTP / WS | 独立麦克风采集分发、回声抑制、讲话轮次与声纹管理 |
| `127.0.0.1:8095` | `audio_service/src/localization_main.py` | HTTP / WS | 高优先级 ALSA 6 通道声源定位、校准与诊断录音 |
| `127.0.0.1:19094` | `audio_service` 内部 | UDP (`M1ER`) | `:8091` 实时播放向 `:8093` 发送 16 kHz 单声道 20 ms 回声参考帧 |
| `127.0.0.1:8096` | `audio_service` 内部 | UDP (`MAW1`) | `:8095` 在启用 X5 BPU 声纹与 v3 指纹校准时向 `:8093` 发送 512 ms 共享窗 |
| `127.0.0.1:12321` | 厂家 `utils_webctl_plugin` | HTTP | 厂家动作、急停与电量/状态查询接口（由 Dashboard 独占封装） |

## 模块实现文档

按子系统拆分为四篇实现详解，每篇均包含数据流、状态机、关键设计决策与文件阅读表：

1. **[端侧语音 Agent 接入层实现](edge-agent-implementation.md)**：进程编排、唤醒/休眠与音频桥接、前后台双入口工具、讲话轮次与声纹绑定、靠近三入口收敛与终态回注、屏幕/文字/绘图链路，以及 `overlays/` 7 个构建补丁说明。
2. **[音频服务实现](audio-service-implementation.md)**：三进程隔离、ROS Domain 43 ↔ 0 域桥与厂家提示音拦截、采集重分块与 `AudioBus`、播放仲裁与双讲抑制、声纹识别与防漂移自学习、声源定位。
3. **[视觉服务实现](vision-service-implementation.md)**：零拷贝相机头订阅与 `img_sub.log` 时间锚定、人体检测解析与脱敏、无依赖短时跟踪状态机、`ResultBus` 并发模型。
4. **[Dashboard 与运动控制实现](dashboard-implementation.md)**：ROS 状态聚合与按需推流、底座控制权仲裁与观测确认、动作序列、主动靠近双隔离 ROS 节点与独立双路停车、声源转头与头部控制冲突仲裁。

另见概念与专项文档：[Agent 交互与设计](agent-design.md)、[前半球呼叫者主动靠近 V2](caller-prelock-v2.md)、[扩展 M1 能力](../guides/extend-m1.md)。

## 端到端代码阅读路线

如果希望按实际业务链路串读源码，建议从以下 5 条路径切入：

1. **一次唤醒对话与简单动作（如“你好小麦，挥挥手”）**
   - [`audio_service/src/input_main.py`](../../audio_service/src/input_main.py)（采集与分发）→ [`audio-service-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/audio-service-bridge.mjs) → [`wake-word.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/wake-word.mjs) / [`native-wake-word.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/native-wake-word.py) → [`main.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs) → [`robot-tools.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs) → [`dashboard/src/motion_control.py`](../../dashboard/src/motion_control.py) → [`dashboard/src/motion_state.py`](../../dashboard/src/motion_state.py)。
2. **说“过来”直到停稳并汇报结果**
   - [`approach-intent.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-intent.mjs) + [`robot-tools.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs) + [`approach-lifecycle.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/approach-lifecycle.mjs) → [`dashboard/src/approach_person.py`](../../dashboard/src/approach_person.py) → [`dashboard/src/approach_perception.py`](../../dashboard/src/approach_perception.py) + [`dashboard/src/interaction_ros.py`](../../dashboard/src/interaction_ros.py) + [`dashboard/src/approach_ros.py`](../../dashboard/src/approach_ros.py)。
3. **问“我是谁”或自报姓名“我叫小明”**
   - [`audio_service/src/speaker_identity.py`](../../audio_service/src/speaker_identity.py) + [`audio_service/src/speaker_learning.py`](../../audio_service/src/speaker_learning.py) → [`speaker-turn-store.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-turn-store.mjs) + [`speaker-identity.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-identity.mjs) → [`robot-tools.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)。
4. **平时朝声源自动转头**
   - [`audio_service/src/localization/capture.py`](../../audio_service/src/localization/capture.py) + [`audio_service/src/localization/service.py`](../../audio_service/src/localization/service.py) → [`dashboard/src/sound_localization_client.py`](../../dashboard/src/sound_localization_client.py) → [`dashboard/src/sound_gaze.py`](../../dashboard/src/sound_gaze.py) → [`dashboard/src/head_command.py`](../../dashboard/src/head_command.py)。
5. **生成图片或显示文字上屏**
   - [`robot-tools.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs) / [`image-mcp.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-mcp.mjs) → [`text-renderer.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-renderer.mjs) / [`image-generation.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-generation.mjs) → [`display-text-worker.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-text-worker.py) / [`display-generated-image.py`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-generated-image.py)。

## 阅读代码前需知的现状与缺口

以下几处行为容易在阅读源码时造成困惑，先记录在此：

- **端侧运行时不是直接运行 `bundle/` 原样文件**：[`sync-edge.ps1`](../../deploy/audio-agent-edge/sync-edge.ps1) 在构建发布包时会先打上 [`overlays/`](../../deploy/audio-agent-edge/overlays) 中的 7 个补丁，再覆盖一批 M1 专用文件。阅读 `main.mjs`、`wake-word.mjs` 等文件时，必须结合补丁理解最终上机行为。
- **声纹服务默认以 `timing_only` 运行**：[`run-input.sh`](../../audio_service/scripts/run-input.sh) 默认 `AUDIO_INPUT_SPEAKER_MODE=auto`，搭配仓库中 `provider: "sherpa_onnx_campplus"` 的 [`speaker.json`](../../audio_service/config/speaker.json) 会回落到只输出讲话时序、不加载识别模型，以避免 CPU 推理挤占实时音频。
- **`/api/expression` 路由与中文字体在仓库内有缺口**：[`expression-bridge.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/expression-bridge.mjs) 与两个 LCD 显示脚本请求 `http://127.0.0.1:8092/api/expression`，Dashboard 也把该路径代理到 `:8092`，但仓库内 [`vision_service/src/main.py`](../../vision_service/src/main.py) 目前未注册此路由；[`dashboard/src/expression_control.py`](../../dashboard/src/expression_control.py) 虽已实现租约式表情仲裁，但未接入 `dashboard/src/main.py`。同时，[`text-renderer.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-renderer.mjs) 默认引用的 `assets/NotoSansCJKsc-Regular.otf` 未随仓库提供。
- **前台 profile 存在 4500 字符截断**：[`start.mjs`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/start.mjs) 默认设 `QWEN_AUDIO_AGENT_ASSISTANT_MAX_CHARS=4500`，而 [`ASSISTANT.md`](../../deploy/audio-agent-edge/bundle/examples/m1-robot/profile/ASSISTANT.md) 超过 5000 字符，未调大上限时尾部约定会被截断。
