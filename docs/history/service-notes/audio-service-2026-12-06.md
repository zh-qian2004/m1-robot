# audio_service — M1 机器人音频与语音能力网关

> 历史快照（2026-12-06 整理前）。当前使用方式见 [音频服务 README](../../../audio_service/README.md)。下文按日期记录的状态和参数不自动适用于当前版本。

> **2026-11-28 主线状态：有问题。** 音频链可提供讲话事件和粗声源方向，但只用于缩小视觉人员候选，不能单独决定身份、距离或直接驱动机器人。外部手机三轮实录得到两条音频链约 `297.3 ms` 的开发用相对修正（保守界 `±50 ms`）；严格质量门为 `2/3` 通过，且尚未证明音频—视觉/LiDAR 的绝对对时，因此未写入可激活运动 profile。

`audio_service` 是独立于 Dashboard 和 Agent 的**二次开发音频与语音能力 Gateway**。
TTS 是当前第一个落地模块，但不是本项目的全部定位；后续 ASR、TSE、VAD、说话人能力、
音频流分发和输入输出仲裁都在同一服务边界内扩展。

业务侧（Dashboard / Agent / 其他进程）只调用本服务的 HTTP 或 WebSocket API。
本服务统一封装厂商 ROS 音频接口、实时音频流、算法 Provider、音频格式、任务状态、
资源仲裁和可观测性，使上层业务不直接依赖声卡、ROS 音频消息或具体供应商 SDK。

当前已实现的 TTS 链路如下：

```text
Dashboard / Agent / 其他业务
  → audio_service 本地 HTTP API (127.0.0.1:8091)
  → DashScope qwen-audio-3.1-tts-flash（voice=longanhuan_v3.1）
  → MP3 解码与格式转换（ffmpeg）
  → 48 kHz / 16-bit / 双声道 raw PCM
  → ROS 2 /audio/speaker_pcm（sensor_msgs/msg/Image, RELIABLE, KeepLast 10）
  → 厂商 media_audio
  → 机器人扬声器
```

`media_audio` 始终是麦克风采集和扬声器播放的唯一硬件进程。本服务：

- 不调用 `aplay`、不打开/占用 `/dev/snd`；
- 不停止、不重启、不接管 `media_audio`；
- 播放期间 `media_audio` PID 不变，`/audio/capture_pcm` 持续发布（实测约 15.6 Hz）；
- 厂商插播通路 `/audio/speaker_pcm_interrupt` 是 `std_msgs/String` 的**预置音频文件名**接口，
  无法承载任意 TTS，未启用（实机证据见第 6 节）。

## 0. Gateway 定位与能力边界

总体架构：

```text
                         ┌─→ 厂商语音插件
USB 麦克风 → media_audio ┤
                         └─→ audio_service
                                ├─→ 电平监控 / WebSocket 音频流
                                ├─→ TSE / VAD / ASR / 说话人能力
                                └─→ Agent / Dashboard / 业务应用

Agent / Dashboard / 业务应用
  → audio_service
  → TTS / 提示音 / 其他音频生成
  → 播放队列与仲裁
  → /audio/speaker_pcm
  → media_audio → 扬声器
```

### 厂商媒体层

`media_audio` 负责 ALSA 和 `/dev/snd`、六通道麦克风阵列、AEC/ANC、扬声器设备和底层
ROS 音频接口。`audio_service` 复用这层能力，不成为第二个硬件采集或播放进程。

### audio_service

本服务是二次开发侧唯一的音频入口、出口和语音算法承载平台，长期负责：

- 单一订阅 `/audio/capture_pcm`，完成缓存、时间戳、格式标准化和多路分发；
- 通过 WebSocket/API 向 Dashboard、Agent和其他服务提供音频输入；
- 承载 TTS、ASR、TSE、VAD、说话人注册/识别/验证等 Provider 或 Processor；
- 统一处理模型配置、云端密钥、任务状态、错误结构、超时和重试；
- 统一处理音频转换、播放队列、优先级、打断和停止；
- 统一提供健康检查、日志、指标、任务历史和资源仲裁。

TSE 在本项目中指 Target Speaker Extraction（目标说话人提取）。目标说话人档案、注册音频、
提取会话及输出流应保存在本项目的数据与 API 边界内，不由各业务项目分别实现。

### 上层应用

Dashboard、Agent和业务应用负责业务决策与交互呈现。它们通过 `audio_service` 使用语音能力，
不需要自行接入 DashScope/ASR/TSE SDK，也不直接访问 ALSA 或厂商 ROS 音频话题。

Agent 本身不属于本项目。`audio_service` 向 Agent 提供音频流、ASR/TSE 结果、TTS和播放控制。

### 当前实现范围

当前版本已完成 TTS、格式转换、ROS 播放、任务队列和 Dashboard 代理。以下能力是 Gateway
的正式后续模块，目前尚未实现：

- `/audio/capture_pcm` 的统一输入订阅与 WebSocket 分发；
- VAD 和流式 ASR；
- TSE、目标说话人档案和提取管线；
- 说话人识别与验证；
- 用户说话打断播报；
- 厂商语音与二次开发语音的完整仲裁。

计划使用统一命名空间扩展 API：

```text
/api/audio/*       音频格式、电平、路由和设备状态
/ws/audio/*        实时音频输入、处理结果和事件流
/api/tts/*         语音合成与播放任务
/api/asr/*         识别任务、流式会话和结果
/api/tse/*         目标说话人档案、提取任务和状态
/api/speakers/*    说话人注册、识别与管理
```

### 说话人识别

`input_main.py` 可从 `config/speaker.json` 注册常驻 `speaker_identity`
Processor。它与 Agent PCM WebSocket 并行消费 Audio Bus，CAM++ 推理在独立线程执行，
不会进入 ROS 回调或阻塞 Realtime 音频发送。接口包括：

```text
GET    /api/speakers/status
GET    /api/speakers
POST   /api/speakers/enroll/start
POST   /api/speakers/enroll/finish
POST   /api/speakers/enroll/cancel
GET    /api/speakers/learning/status
POST   /api/speakers/{speaker_id}/learning/rollback
DELETE /api/speakers/{speaker_id}
WS     /ws/speakers/events
```

模型文件默认位于
`/userdata/audio_service/models/speaker/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`。
注册数据只保存归一化 embedding，不保存原始 PCM，文件权限为 `0600`。可使用
`scripts/benchmark_speaker.py` 从实时输入采集 PCM，并测量模型加载、推理 P50/P95 和
Realtime Factor。

`1.1.0` 起，注册默认累计至少 3 个有效片段（总有效人声 6 秒）并自动完成，档案保存
归一化后的多样本中心、样本数量和离散度。识别不再直接丢弃所有短片段：证据不足时先返回
`insufficient_audio`，并在 5 秒窗口内累计相邻短片段供下一轮判定。播放占优、低信噪比、
削波、低分数和低 margin 会分别计入 `/api/speakers/status` 的 `decisions`，便于使用真实
麦克风数据校准 `threshold`，而不是直接猜测阈值。注册期间只接收播放空闲时的人声，
普通识别允许回声抑制器确认的近端双讲语音。

`1.2.0` 起，语音活动门限根据实时噪声底自适应，在 `-55～-35 dBFS` 内以“噪声底
+ 6 dB”动态调整；状态接口同时返回当前实际门限，避免固定 `-42 dBFS` 把远场语音
大量过滤。

`1.3.0` 起支持在线声纹学习，配置位于 `config/speaker.json` 的 `learning`。
当前启用自动匿名注册和已知声纹增强：每个独立片段至少 2 秒、SNR 至少 15 dB、
削波比例不超过 0.001，并排除所有包含播放帧的片段（包括 near_end 双讲）。
短句拼接证据不参与学习。陌生声音与所有已知模板相似度不超过 0.25 时进入内存候选簇，
簇内所有样本相似度至少 0.55，至少 4 次发言、累计至少 5 秒后创建 `guest-*`，角色固定为 guest。
候选簇最多保留 20 条样本。每条样本至少 2 秒，因此当前至少需要累计 8 秒有效语音。
候选簇最多 32 个，一小时过期，重启清空；正式档案默认最多 100 个。

已知声音只有相似度至少 0.60、领先第二候选至少 0.12 才能增强；每 30 秒最多一次，
以 5% 权重更新，更新后与原始锚点相似度至少 0.90。保留最近 12 个 embedding 和
5 次更新快照；rollback 接口逐次恢复快照。以上为保守初始参数，需要通过真实语音校准。
识别阈值仍独立为 0.3；自动增强不会修改身份名称、角色或识别阈值。
注册和增强不训练 CAM++ 模型，只更新持久化模板，不保存原始 PCM。
新增事件为 `speaker.auto_registered`、`speaker.enhanced` 和 `speaker.learning.failed`，
通过现有事件 WebSocket 发布。状态及列表接口不返回 embedding 或快照内容。
自动注册只能确定声音相近，无法推断真实姓名；重叠人声、电视或其他外部音源仍可能产生
错误候选，可用既有删除接口管理匿名档案。

交互式声纹校准可在本机 PowerShell 执行：

```powershell
powershell -ExecutionPolicy Bypass -File D:\projects\m1-robot\audio_service\scripts\calibrate-speaker.ps1
# IP 变化时追加 -RobotIp 192.168.137.235
```

程序通过 SSH 连接机器人，备份模板、暂停 Agent 和自动学习，显示说话人/场景菜单。
模型加载后等用户按回车才开始每轮 90 秒采样，每句话停顿 1～2 秒。
`r` 查看汇总，`q` 保存退出并恢复原学习开关及 Agent 状态；Ctrl+C 也执行恢复。
SSH 意外断开时重新运行会继续未完成会话，随后输入 `q` 恢复。
输出位于 `/userdata/audio_service/data/calibration/<会话>/`，包括模板快照、
带身份标签的 embedding/全库相似度/质量指标及 `summary.json`；不保存录音、不自动修改阈值。
不同真人使用不同标签；验证场景应另录一轮，不与调参样本混用。

输入链路诊断录音可由操作者自行控制起止：

```powershell
powershell -ExecutionPolicy Bypass -File D:\projects\m1-robot\audio_service\scripts\diagnose-audio.ps1
```

默认机器人地址为 `192.168.137.169`，可用 `-RobotIp` 覆盖。第一次回车开始，第二次回车结束，
最长 5 分钟；程序不唤醒、不休眠、不播放声音、不更改 Agent 配置。
同时保存 8091 主输入和 8093 Agent 输入的 16kHz 单声道 WAV，以及带墙钟时间、
序号、队列深度和丢帧计数的 JSONL。两路可能存在不同丢帧，比较时需按元数据对齐，
不能仅按 WAV 样本下标相减。结束后自动下载到 `artifacts/audio-diagnostics/`。

所有模块共用统一任务 ID、状态阶段、错误结构、幂等语义、密钥管理和健康检查。

## 1. 目录结构

```text
/userdata/audio_service/            # 机器人端（部署目录）
├── config/
│   ├── service.json                # 服务配置（不含任何密钥）
│   ├── requirements.txt            # Python 依赖
│   └── runtime.env                 # DASHSCOPE_API_KEY，权限 600
├── src/
│   ├── main.py                     # FastAPI 入口 + 日志轮转 + CA 配置
│   ├── tts_service.py              # 编排：合成→解码→发布→播放等待，串行队列
│   ├── dashscope_provider.py       # DashScope 封装（错误归并 / 脱敏 / 统计）
│   ├── audio_converter.py          # MP3 → 48k/16bit/2ch PCM，格式校验与分包
│   ├── ros_pcm_publisher.py        # /audio/speaker_pcm 发布、节奏控制、状态采集
│   ├── queue_manager.py            # 容量有限、支持优先级的串行队列
│   └── state.py                    # 任务状态机、历史、幂等缓存、密钥脱敏
├── scripts/{run.sh,stop.sh,status.sh}
├── tests/                          # mock Provider / mock ROS publisher
├── logs/                           # audio_service.log（5 MB × 3 轮转）、console.log
├── data/                           # PID 文件、ROS_HOME
└── .venv/                          # Python 虚拟环境
```

本地工作区对应目录：`D:\projects\m1-robot\audio_service`。

## 2. 部署与启动

```bash
# 1) 依赖（机器人端已建好 venv）
python3 -m venv /userdata/audio_service/.venv
LD_LIBRARY_PATH=/middleware/pub/lib /userdata/audio_service/.venv/bin/pip install \
  -r /userdata/audio_service/config/requirements.txt

# 2) 运行密钥（权限 600，不进版本库、不进日志）
cat > /userdata/audio_service/config/runtime.env <<'EOF'
DASHSCOPE_API_KEY=sk-xxxxxxxx
EOF
chmod 600 /userdata/audio_service/config/runtime.env

# 3) 启停与状态
/userdata/audio_service/scripts/run.sh      # 幂等：已在运行则直接返回 0
/userdata/audio_service/scripts/status.sh
/userdata/audio_service/scripts/stop.sh     # 只停止本项目进程（校验 cmdline）
```

`run.sh` 启动前依次检查：venv、`config/service.json`、`ffmpeg`、`runtime.env` 与
`DASHSCOPE_API_KEY`、`127.0.0.1:8091` 端口占用；随后导出 ROS/厂商库环境、
`SSL_CERT_FILE`（见第 8 节），后台启动并轮询 `/api/health` 确认就绪。

## 3. 配置（config/service.json）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `service.host/port` | `127.0.0.1` / `8091` | 只允许回环地址，非回环会被强制改回 |
| `tts.model` | `qwen-audio-3.1-tts-flash` | DashScope 模型 |
| `tts.voice` | `longanhuan_v3.1` | 音色 |
| `tts.base_websocket_api_url` | 自定义 workspace endpoint | wss 推理地址 |
| `tts.api_key_env` | `DASHSCOPE_API_KEY` | 密钥环境变量名 |
| `tts.max_text_length` | `300` | 文本上限 |
| `tts.synthesis_timeout_seconds` | `30` | 云端合成超时 |
| `tts.decode_timeout_seconds` | `30` | ffmpeg 解码超时 |
| `tts.idempotency_ttl_seconds` | `600` | `client_request_id` 幂等窗口 |
| `queue.capacity` | `8` | 串行播放队列容量，满则 429 |
| `queue.publish_timeout_seconds` | `180` | 单任务发布总超时 |
| `queue.playback_drain_seconds` | `0.4` | 最后一包后的厂商缓冲尾部等待 |
| `audio.chunk_ms` | `60` | 分包时长，48000×0.06×2×2 = 11520 B |
| `audio.publish_lead_chunks` | `2` | 预发 2 包（约 120 ms）抗抖动 |
| `audio.clean_child_env` | `true` | ffmpeg 子进程清空 `LD_LIBRARY_PATH`（见第 8 节） |
| `ros.speaker_topic` | `/audio/speaker_pcm` | 扬声器输入 |
| `ros.encoding` | `pcm_48000_16_2` | 固定 |
| `ros.qos_depth` | `10` | RELIABLE + KeepLast(10) |

## 4. API

服务只监听 `http://127.0.0.1:8091`。

### `GET /api/health`

```json
{
  "status": "ok",
  "version": "1.0.0",
  "uptime_seconds": 128.4,
  "provider": {"available": true, "reason": null, "model": "qwen-audio-3.1-tts-flash", "voice": "longanhuan_v3.1", "last_error": null},
  "ros": {"available": true, "topic": "/audio/speaker_pcm", "encoding": "pcm_48000_16_2", "subscribers": 1, "capture_rate_hz": 15.62, "last_error": null},
  "queue": {"pending": 0, "capacity": 8},
  "media_audio": {"process": "media_audio", "running": true, "pid": 21938, "pids": [21938]},
  "last_error": null
}
```

`status` 为 `ok` 需同时满足：Provider 可用、ROS 发布器可用、`media_audio` 存活。

### `POST /api/tts/speak`

```bash
curl -sS -X POST http://127.0.0.1:8091/api/tts/speak \
  -H 'Content-Type: application/json' \
  -d '{"text":"你好，我是小乐机器人。","client_request_id":"demo-1","priority":"normal","interrupt":false}'
```

```json
{
  "ok": true,
  "deduplicated": false,
  "task_id": "d7eeea24a1c24b74",
  "phase": "queued",
  "queue_position": 0,
  "queue_size": 1,
  "current_task_id": null,
  "model": "qwen-audio-3.1-tts-flash",
  "voice": "longanhuan_v3.1",
  "task": {"task_id": "d7eeea24a1c24b74", "phase": "queued", "text": "…", "timestamps": {"queued": 1794291045.836}}
}
```

- 新任务返回 `202`；`client_request_id` 幂等命中返回 `200` 且 `deduplicated=true`；
- 空文本 / 超长分别返回 `invalid_text` / `text_too_long`（400）；
- 队列满返回 `queue_full`（429）；
- `priority=high` 或 `interrupt=true` 会插到队首（见第 6 节）。

### `POST /api/tts/stop`

停止当前任务的后续 PCM 发布并清空队列：

```json
{
  "ok": true,
  "cancelled_queued": 2,
  "current_task_id": "d7eeea24a1c24b74",
  "current_phase": "publishing",
  "estimated_remaining_playback_seconds": 0.12,
  "pcm_publishing_stopped": false,
  "playback_control": {"interrupt_topic": "/audio/speaker_pcm_interrupt", "enabled": false, "reason": "…"}
}
```

本服务保证「不再发送新的 PCM」。已经进入厂商缓冲的音频无法撤回，
因此用 `estimated_remaining_playback_seconds` 如实报告剩余播放量。

### `GET /api/tts/status`

返回模型/音色、Provider 可用性与计数、当前任务、队列、最近 5 条任务、
ROS 发布状态（含 `published_packets`、`capture.rate_hz`）、`media_audio` PID 与最后错误。

### `GET /api/tts/history?limit=20`

最近任务（默认 50 条环形缓存），含阶段时间戳、各阶段耗时、PCM/发布统计与错误摘要。

### 任务阶段

```text
queued → synthesizing → decoding → publishing → waiting_playback → succeeded
                                                                ↘ failed / cancelled
```

| 阶段 | 含义 |
| --- | --- |
| `queued` | 已入队，等待串行 worker |
| `synthesizing` | 调用 DashScope |
| `decoding` | ffmpeg MP3 → PCM |
| `publishing` | 按 60 ms 节奏发 `/audio/speaker_pcm` |
| `waiting_playback` | 最后一包后的厂商缓冲尾部 |
| `succeeded` / `failed` / `cancelled` | 终态 |

## 5. 音频规范与校验

| 项 | 值 |
| --- | --- |
| 采样率 | 48000 Hz（`PcmAudio.validate()` 强校验） |
| 位深 | signed 16-bit little-endian（`sample_width=2`） |
| 通道 | 2 |
| 分包 | 11520 B = 2880 帧 = 60 ms |
| 末包 | 若不足 11520 B，按 4 B 帧对齐（必要时补 0，最多 3 B），不补齐到整包 |
| 发布节奏 | 单调时钟 `time.monotonic()`，第 i 包目标时刻 `start + max(0, i-2) × 60 ms` |

每条消息：`height=1`、`width=step=len(pcm)`、`encoding=pcm_48000_16_2`、`is_bigendian=false`、
`header.stamp=now()`。发布统计记录 `packets/expected/dropped/chunk_bytes/duration/rate_hz/
measured_rate_hz/lag_events`，以及 `media_audio_pid_before/after`、
`capture_rate_hz_start/end`，便于验收。

## 6. 播放仲裁

- 服务内**单 worker 串行队列**：任意时刻只有一个任务向 `/audio/speaker_pcm` 发布；
  多 Dashboard / Agent 并发请求只会排队，不会叠音。
- `priority=high` 或 `interrupt=true` 插到队首，但仍需等当前任务发布完（或先 `/api/tts/stop`）。
- **厂商插播通路不能承载 TTS**：`/audio/speaker_pcm_interrupt` 是 `std_msgs/msg/String`，
  载荷是 `/userdata/joyin/interrupt_pcm/` 下预置 PCM 的引用，不是音频数据。实机日志
  2026-11-10 14:20:33 记录到厂商自身插播：

  ```text
  [ros2_speaker_subscriber.cpp:855] clear normal pcm queue
  [ros2_speaker_subscriber.cpp:876] [插播帧2] 找到音频文件: /userdata/joyin/interrupt_pcm/0014_voice.pcm
  [speaker_stream_play.c:1176] 插播切换已清空旧队列: 正常2块(22.5KB), 插播0块(0.0KB)
  [speaker_stream_play.c:1208] 插播批次入队完成: 31块, 约1770ms
  ```

  即插播会**清空 normal 队列并抢占播放**，所以 `interrupt=true` 只做队首插队，
  `playback_control.enabled=false` 如实上报（原因同上）。
- **厂商停止话题未生效**：`/audio_stop/msg`（`std_msgs/String`）在 `publishing` 阶段
  发布空消息后，厂商继续正常消费队列直到 `声卡播放完成通知已发布`，
  无法作为 `/api/tts/stop` 的厂商侧停止手段。未确认语义的控制话题一律不调用。
- **播放完成回执存在但是全局量**：`/audio/speaker_pcm_status`（`std_msgs/msg/Int32`）
  在整段 PCM 播完时发布 `data=1`（实测 14:22:49.671、14:23:00.809），
  但它不携带任务 ID，且厂商插播也会触发，因此只作为观测字段暴露，
  不作为任务成功的判据；`waiting_playback` 仍按包时长 + 固定缓冲估算。

## 7. 错误码

| code | HTTP | 场景 |
| --- | --- | --- |
| `invalid_text` | 400 | 空文本 / 非字符串 / 含 NUL |
| `text_too_long` | 400 | 超 `max_text_length` |
| `invalid_priority` | 400 | priority 非 normal/high |
| `queue_full` | 429 | 队列达到容量 |
| `provider_unavailable` | 503 | 未配置 `DASHSCOPE_API_KEY` 或 SDK 缺失 |
| `provider_error` | 502 | 云端报错 / 返回空音频 |
| `provider_timeout` | 504 | 合成超时 |
| `decode_failed` | 502 | ffmpeg 解码失败 / 无输出 |
| `decode_timeout` | 504 | 解码超时 |
| `decode_unavailable` | 503 | 找不到 ffmpeg |
| `pcm_format_invalid` | 500 | 输出格式或帧对齐不符合规范 |
| `ros_unavailable` | 503 | rclpy / 发布器不可用 |
| `publish_timeout` | 504 | 发布阶段超时 |
| `service_stopping` | 503 | 服务正在停止 |
| `task_not_found` | 404 | `GET /api/tts/task/{id}` 未知任务 |
| `internal_error` | 200→任务 failed | 未预期异常（写入任务错误） |

所有错误响应体统一为 `{"error": {"code", "message", "detail"}}`，
`message` 与 `detail` 中出现的密钥一律替换为 `sk-xxx****`。

## 8. 实机环境注意事项（踩坑记录）

1. **根文件系统只读、默认 CA 库为空**：`/usr/lib/ssl/cert.pem` 不存在，
   直接 `ssl.create_default_context()` 的证书数为 0，wss 握手报
   `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`。
   解决：`main.py` 启动时把 `SSL_CERT_FILE` 指向 venv 内 `certifi` 的 `cacert.pem`
   （`run.sh` 同样导出，`REQUESTS_CA_BUNDLE` / `WEBSOCKET_CLIENT_CA_BUNDLE` 一并设置）。
2. **`libssl.so.3` 不在默认路径**：venv 内的 Python 需要
   `LD_LIBRARY_PATH=/middleware/pub/lib` 才能 `import ssl`。
3. **ROS 的 `LD_LIBRARY_PATH` 会打死系统 ffmpeg**：sourcing `/middleware/humble/setup.sh`
   后 `ffmpeg` 报 `libXrandr.so.2: cannot open shared object file`（该库在镜像中不存在）。
   解决：`AudioConverter` 给 ffmpeg/ffprobe 子进程使用清空 `LD_LIBRARY_PATH` 的环境
   （`audio.clean_child_env=true`），不影响父进程的 ROS/SSL 依赖。
4. **系统 `curl` 缺 `libcurl.so.4`**：该库只存在于 `/app/joyin/lib/thirdparty`，
   默认 `LD_LIBRARY_PATH` 下 `curl` 直接报 `cannot open shared object file`。
   `run.sh` 已把该目录放进 `LD_LIBRARY_PATH`（健康检查可用）；`status.sh` 改为用
   venv Python 的 `urllib` 查询，不再依赖 `curl`。
5. **mp3 源参数**：实测 DashScope 返回 128 kbps / 22.05 kHz / 单声道 MP3，
   经 ffmpeg 转 48 kHz 双声道后字节数为 4 × 采样帧数，帧对齐校验通过。
6. **`media_audio` 会“静默降级”**（本次实机最大的坑）：若它启动瞬间 `hw:2,0` 被占用
   （例如上一次 `aplay`/ESPeak 测试残留），日志会记录

   ```text
   [E][speaker_stream_play.c:322] 错误: 打开PCM设备失败 - Device or resource busy
   [E][ros2_speaker_subscriber.cpp:178] 音频播放器初始化失败: -16，但继续运行（音频播放功能将不可用）
   [I][ros2_speaker_subscriber.cpp:706] 音频播放器未初始化，跳过播放
   ```

   此时进程仍然 running、`/audio/capture_pcm` 正常、订阅者也在，但**所有扬声器 PCM 被丢弃**，
   PID 与 ROS 图都看不出异常。部署和验收前必须确认：

   ```bash
   grep -E '音频播放器初始化成功|音频播放器初始化失败' /userdata/log/media_audio/media_audio.log | tail -2
   # 期望: speaker_stream_play.c:427] 音频播放器初始化成功: rate=48000, period=720帧(~15ms) ...
   ```

   修复方式：确认没有进程占用 `/dev/snd` 后重启 `media_audio`（本次用
   `/userdata/developer/dashboard/scripts/ensure_media_audio.sh`），并确认新进程打印
   “音频播放器初始化成功”。重启属于一次性排障，**本服务正常运行期间不会重启它**。
7. **`media_audio` 重启会重置扬声器音量**：启动日志会先显示厂商初始化值。
   当前维护入口必须携带 `ALSA_CONFIG_PATH=/userdata/audio_service/config/alsa-localization.conf`，
   等 `/audio/capture_pcm` 恢复新鲜数据后，再由 Dashboard `ensure_media_audio.sh` 自动把
   DAC 恢复到听感刻度 `40%`（`-15 dB`）并回读验证。Agent/Dashboard 允许设置范围为
   `0–60%`，其中 `60%` 对应 `-5 dB`。

## 9. 测试

```bash
cd /userdata/audio_service && .venv/bin/pytest -q      # 31 项，全部使用 mock
```

覆盖：文本校验、幂等、队列容量与优先级、Provider 成功/错误/超时、解码失败、
PCM 格式与帧对齐、60 ms 分包、发布节奏（真实 `RosPcmPublisher` + 假消息/假节点）、
发布取消、停止清队列、状态与历史载荷、密钥脱敏（含 `sk-ws-` 形式的 workspace key）、
真实 ffmpeg 解码（有 ffmpeg 时执行）。

## 10. 实机验收记录

跨模态交互新增 `speaker.turn.ended`，在身份推理前发布。`speaker.turn.started`、
`speaker.turn.ended` 与 `speaker.identity` 携同源音频帧的实例ID、首末序号（末序号包含）、
采集估计的单调时钟及UTC区间；`occurred_at` 继续表示事件发布时间。
这些字段来自 ROS 到达锚点重分帧，不能当作 ADC 硬件时刻。未提供独立的上游延迟证据时，
`audio_upstream_latency_verified=false`、`audio_timing_uncertainty_ms=null`；队列不连续或
时钟跳变会令 `audio_timing_available=false`。只保留时间元数据，不额外保存 PCM。

当前输出时间轴明确标记为 `monotonic_sample_clock_anchored_to_ros_arrival`。ROS 到达间隔异常
只增加 `arrival_gap_count`；当消息带有连续的源时间戳时，它不会自动制造音频 discontinuity。
只有源时间戳倒退、真实源时间缺口，或消息没有源时间戳而到达间隔异常等无法排除的情况，才增加
`discontinuity_count` 并记录原因。该修复只证明相对样本时间连续，不证明采集硬件到 ROS 的
物理绝对延迟，因而不会把 `audio_upstream_latency_verified` 自动设为 true。

环境：2026-11-10，`ROS_DOMAIN_ID=0`、`ROS_LOCALHOST_ONLY=1`，
`media_audio` PID 15606（重启后新实例，播放器已初始化成功），
扬声器 `DAC` 为厂商默认 −15 dB，测试均为短文本。

### 10.1 验收语句（含唤醒词，被厂商插播打断）

测试文本：`你好，我是小乐机器人，语音服务测试成功。`

| 项 | 结果 |
| --- | --- |
| DashScope | 成功，MP3 61113 B，128 kbps / 22050 Hz / 单声道，latency 1484.6 ms |
| 转换后 PCM | 48 kHz / 16-bit / 2 ch，732268 B，183067 帧，3.814 s |
| ROS 发布 | 64/64 包，每包 11520 B，3.673 s，标称 16.67 Hz（实测 17.42 Hz），丢包 0，滞后 0 |
| `media_audio` PID | 15606 → 15606（未变，running） |
| `/audio/capture_pcm` | 播放期 15.60–15.68 Hz |
| 厂商侧接收 | `[SPEAKER_INPUT] frames=16, pcm=922.0ms`、`[PLAYBACK] queue=180ms(normal=3) … state=RUNNING, xruns=0` |
| 打断情况 | 14:20:33 厂商自身插入 `0014_voice.pcm`（31 块 ≈1770 ms）并清空 normal 队列，本段播报被截断 |
| 任务耗时 | 5.757 s（合成 1.515 s / 解码 0.082 s / 发布 3.723 s / 尾部 0.432 s） |

### 10.2 完整播放（不含唤醒词）

测试文本：`语音服务测试成功`

| 项 | 结果 |
| --- | --- |
| ROS 发布 | 28/28 包，每包 11520 B，1.512 s，标称 16.67 Hz（实测 18.52 Hz），丢包 0 |
| 转换后 PCM | 48 kHz / 16-bit / 2 ch，320996 B，80249 帧，1.672 s |
| 厂商侧播放 | `[PLAYBACK] … state=RUNNING, primed=1, xruns=0`，末尾 `声卡播放完成通知已发布: data=1`（14:22:49.671） |
| `media_audio` PID | 15606 → 15606（未变） |
| `/audio/capture_pcm` | 播放期 15.56–15.65 Hz |
| 任务耗时 | 3.156 s（合成 1.067 s / 解码 0.121 s / 发布 1.563 s / 尾部 0.401 s） |

### 10.3 其他验收项

| 项 | 结果 |
| --- | --- |
| **现场实听** | **确认听到**：14:32:44 以听感 30%（`DAC` −22 dB，低于 50% 限制）播报「语音服务测试成功」，1.51 s / 28 包，厂商日志同步出现 `state=RUNNING` 与 `声卡播放完成通知已发布: data=1` |
| 厂商停止话题 | `/audio_stop/msg` 空消息在播放中发布无效，播放继续到 `data=1` 完成回执 |
| 任务总耗时参考 | 7.04 s（长句 4.7 s 音频，79 包，无丢包） |
| 声学复核 | `/audio/capture_pcm`（AEC 后）播放中位数 −72.8 dB、基线 −68.7 dB；`/audio/capture_pcm_origin` 中位数 −63.8 dB 对基线 −63.9 dB。厂商 AEC 会抵消自身播报，**麦克风不能作为“是否出声”的判据** |
| Dashboard 代理 | `POST /api/tts/speak` → 202，任务成功，PID 未变，history 正常 |
| 离线降级 | 停止 audio_service 后 Dashboard 返回 503 `service_unavailable`（`transport: Connection refused`） |
| 密钥 | 源码 / 日志 / 配置 / API 响应中 0 处明文；`runtime.env` 权限 600 |
| 单元测试 | audio_service 31 项通过；Dashboard TTS 客户端 13 项通过 |

> 说明：本轮 `media_audio` 曾被重启一次以修复播放器初始化失败（见第 8 节第 6 条），
> 重启后厂商把 `DAC` 恢复为默认 −15 dB；测试音频总时长均 ≤ 4.7 s。


## 11. 已知限制与下一步

1. **厂商插播通路未启用**：`/audio/speaker_pcm_interrupt` 已确认是
   “预置 PCM 文件引用”接口（`String` + `/userdata/joyin/interrupt_pcm/*.pcm`），
   只能播厂商内置提示音，不能播任意合成长句。若后续需要“真打断”，需厂商提供
   `interrupt` 队列的二进制载荷或带任务 ID 的控制协议。当前 `interrupt=true` 只是插队首。
2. **停止粒度受厂商缓冲限制**：已提交的包无法撤回，`/api/tts/stop` 只能保证不再发送
   新 PCM，并用 `estimated_remaining_playback_seconds` 报告残余；`/audio_stop/msg`
   实测无效，未找到可用的厂商侧停止接口。
3. **播放完成回执不可归因**：`/audio/speaker_pcm_status` 的 `data=1` 是全局通知，
   不带任务 ID，且厂商插播也会触发，因此 `waiting_playback` 仍按包时长估算。
4. **厂商插播会抢占普通 TTS**：当厂商业务（如唤醒回应）插入预置 PCM 时，normal 队列会被清空，
   本服务已发布的剩余包被丢弃；任务仍标记成功，但实际被截断。需要在业务层避免
   TTS 文本中包含唤醒词，或后续接入厂商播放状态做失败上报。
5. **合成超时不会中断线程**：`asyncio.to_thread` 无法强制结束底层 wss 调用，
   超时后线程会自行结束时释放；频繁超时建议重启服务。
6. **单实例**：本地只监听 `127.0.0.1:8091`，多机器人部署需各自实例。
7. **服务治理**：给 `/api/tts/speak` 增加按调用方限流，并把 `audio_service` 纳入
   开机自启与守护（当前由 `scripts/run.sh` 手工/脚本拉起）。
8. **统一输入 Gateway**：下一阶段由本服务单一订阅 `/audio/capture_pcm`，向 Dashboard、
   Agent、ASR和TSE 分发；迁移完成后，其他二次开发项目不再直接订阅音频 ROS 话题。
9. **ASR/VAD**：在统一输入管线上增加语音分段、流式识别、会话状态与增量结果事件。
10. **TSE/说话人能力**：增加目标说话人档案、注册、提取、识别和验证 API，并统一管理
    模型、音频样本、任务与输出流。
11. **目标边界**：TTS、ASR、TSE 等是 Gateway 内部可替换能力模块；上层项目全部依赖
    `audio_service` API，不再分别形成绕过 Gateway 的音频通路。

## 12. 三麦定位后台

独立进程 `src/localization_main.py` 使用既有 Python 环境中的 NumPy、FastAPI、
uvicorn 和系统 libasound。启动/停止入口为 `scripts/run-localization.sh`、
`scripts/stop-localization.sh`；实机总启停脚本会管理该进程。状态接口为
`GET /api/audio/localization`，标定接口为
`GET /api/audio/localization/calibration` 与
`POST /api/audio/localization/calibration/{start,commit,reset}`。
8095 仅本机可访问，8091 和 Dashboard 均有对应 HTTP 代理。

共享采集配置 `config/alsa-localization.conf` 固定 USB 设备 16 kHz、S16_LE、
六通道，厂商 `media_audio` 和定位进程都使用 `m1_shared_capture`（ALSA dsnoop）。
定位只取同步通道 `[0,2,3]`，不改变原有单声道 AEC 输入。安装脚本
`deploy/install-shared-capture.py` 会备份厂商配置及启动文件，验证两路真实采集，
失败则恢复。已部署记录在 `data/shared-capture-installed.json`；恢复使用
`--restore /userdata/audio_service/backups/before-shared-capture-<时间>`。

算法使用 GCC-PHAT 时差与 SRP-PHAT 搜索。当前几何未知，先用前方 0°及左右
±45°语音模板做经验标定；结果为已标定模板中的粗方向，仅适用于相近高度和前方。
已生效模板保存在 `data/localization-calibration.json`，跨重启保留，不保存原始音频。
测得真实麦克风坐标后，可在 `config/localization.json` 配置几何模式。
未标定、低信噪比、单频噪声、削波、多峰歧义、播放/余音、过期均不返回有效角度。
播放状态不可用时也暂停方向判定，原 ASR 输入继续工作。

测试：`python -m unittest discover -s tests -p 'test_localization*.py'`。

在 Windows 本机运行交互标定向导（Python 标准库和系统 SSH 即可）：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization.py" --host 192.168.137.169
```

脚本自动建立 SSH 转发。每个方向就位后按回车，倒计时 3 秒后开始采样，
默认持续讲话 8 秒；实时显示有效帧和拒绝原因。失败可以原地重试，三方向
合格后再按回车提交。`q` 或 Ctrl+C 退出会保留服务端草稿与已有标定。
左右以机器人为参照；建议保持约 1 米距离、相同说话高度和头部姿态，
标定期间暂停 Agent 对话或持续朗读，避免机器人回复影响采样。
`--duration 12` 可延长单次采样；`--url http://127.0.0.1:18095` 仅用于
已转发的 8095 定位端口。运行向导本身不会自动开始采样。

若多次不合格，运行带标签的诊断模式：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization.py" --host 192.168.137.169 --diagnostic
```

依次按提示采集 5 秒静默、8 秒正前方讲话、8 秒左前方讲话，每段自行按回车
触发倒计时。该模式只读取数值状态，不修改标定草稿。逐次交互和诊断快照保存在
本机 `audio_service/data/localization-sessions/<UTC时间>/manifest.json` 与
`events.jsonl`，按处理计数去重，并标记旧帧、边界帧与未知时间。
记录包含各通道电平、噪底、绝对电平/SNR/频谱门控、相关性及三对时差；不保存音频。

机器人端每次正常标定的完整结果与逐帧诊断保存在
`/userdata/audio_service/logs/localization-calibration.jsonl`，默认每份 2 MiB、
保留 2 份轮转备份。部分合格草稿单独原子保存到
`data/localization-calibration-draft.json`，与已生效模型分开，跨重启恢复。

2026-11-14 修复噪底估计：普通采集缺口只清方向历史，不重置已学噪底；
绝对电平未过门槛的高 SNR、宽带、空间相关且时差闭合的声音，不再无条件当作
背景更新。它仍受原有活动门槛拒绝，`noise_updated/noise_update_reason` 可查询。

若状态日志显示某些麦克风对时差跳峰，需要保存原始波形进一步区分通道映射、
频响或极性与相关算法问题。显式开启六通道录音诊断：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization.py" --host 192.168.137.169 --diagnostic --record-raw
```

按脚本逐段完成静默 3 秒、正前方讲话 8 秒、左前方讲话 8 秒。保持机器人头部、
距离和说话高度，暂停 Agent 对话并确保扬声器安静；提示开始后循环朗读，直到
脚本提示本阶段结束。会话目录增加 `silence.wav/front.wav/left.wav` 和同名 JSON，
WAV 为 6 通道、16 kHz、PCM16，经格式及完整帧数校验才标记录音成功。默认模式
仍不保存音频，原标定草稿保持不变。

录音复用定位进程现有六通道 reader 的旁路，不增加硬件读取者；独立线程写盘。
8095 提供 `POST /api/audio/localization/recording/start`（`label,duration_seconds`）、
`GET /api/audio/localization/recording/{id}`、`GET .../{id}/audio`。
单次最多 12 秒，同步缺口或断流会终止；机器人只保留最近 6 段，文件权限 600。
本机保存的录音可运行只读离线助手：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/analyze-localization-recordings.py" "<会话目录>"
```

它比较六通道信号与 `[0,2,3]`、`[1,2,3]` 两种映射假设，输出诊断 JSON，
不自动改变麦克风映射、阈值或标定。静默参考 SNR 与在线自适应 SNR 分开报告。

### 当前噪声参考定位模式

2026-11-14 的六通道录音确认：USB 通道 0、1 逐样本相同；有效语音通道仍取
`[0,2,3]`。通道 0 的频段响应及背景相关性与另两路不同，原先全频等权 PHAT
独立取峰容易误选背景峰。当前配置启用 `data/localization-noise-profile.npz`：
静默 PSD/交叉谱参考、5 个连续 64 ms 窗的频谱平均、噪声频权和已标定模板 SRP。
模板模式在候选模板时差处评估相关性，不再先用全局独立峰的闭合条件否决真方向。

该模式的绝对电平门槛为 −62 dBFS，SNR 门槛仍为 6 dB；默认无 profile 的旧模式
保持原设置。profile 模式采用参考中的固定噪底，并公开 `noise_profile_id`、
`processing_version`、`analysis_window_ms`、完整窗口起止/中心及对应数据年龄。
完整跨度为 320 ms，暖机或数据缺口后须重新积满；削波按整个窗口检查。
噪声环境或麦克风增益改变时应重录静默并重新验证参考。

profile 与模板严格绑定。参考文件无效时只使定位服务降级；跨版本旧模型不被静默
复用，覆盖前按内容哈希备份。已用本次原始录音重放生成前方和左前方部分草稿，
分别保留 55、29 个合格窗口；它们仍不足以启用有效角度。补采右前方：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization.py" --host 192.168.137.169 --positions right
```

此命令保留前、左草稿，仅引导右侧采样，最后仍由用户确认应用完整三方向模型。
当前验证限于同一环境、相近高度及前方范围；两位置留出试验只是候选标签验证，
不代表完整三方向或任意环境性能。

### 360° 二维几何模式

连续方位模式固定使用原始通道 `[0,2,3] = [背部、机器人左肩、机器人右肩]`。
`geometry_2d` 根据三麦坐标、固定通道延迟和麦克风对权重生成 `[-180,180)`
候选时差，以加权 SRP-PHAT 输出 `base_link` 水平角；不输出距离或俯仰角。
旧 `m1-localization-calibration/v1` 三模板模型继续兼容，只有 v2 模型原子提交成功后
才切换，模型切换同时撤销旧的当前／近期方向。

由用户主动运行几何标定向导：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization-geometry.py" --host 192.168.137.169
```

向导默认覆盖每 30° 一个方向。每段录音前都会说明用途并等待确认，`b` 返回、`q`
保留草稿退出、Ctrl+C 中断；它不会自行开始麦克风录音。默认在本机会话目录生成
48 kHz、单声道 PCM16、400–3800 Hz 带限噪声，确认倒计时后通过本机默认音频输出
自动播放；应只连接一只位于约 1 米、麦克风高度的外部扬声器。`--signal-file` 可指定
足够长的自备单声道 PCM16 WAV，`--no-playback` 则完全不控制播放。不使用机器人自身
扬声器。拟合联合约束三对
时差闭合，求相对二维声学坐标和固定通道延迟；至少需要 8 个方向且圆周最大空缺不超过
90°。结果先保存为本机会话目录中的 `geometry-model.json`，再次确认才提交
`POST /api/audio/localization/geometry/commit`。拟合残差只说明模型贴合度，不是方向准确率；
启用后仍需用未参与拟合的角度做独立验收。

所有几何角度采用机器人 `base_link`：`0°` 为机器人正前方，正角朝机器人左侧，
负角朝机器人右侧；面对机器人时，机器人的左侧是操作者的右侧。历史上按操作者
左右命名的经验模板不能直接当作 `base_link` 角度使用。

由于背部麦克风存在方向相关的频率相位响应，当前连续方位算法不要求三对麦克风
在同一帧全部通过统一门控，而是按频点可靠性动态加权。数据集由用户主动运行
六通道外部宽带数据集采集器获得：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/collect-localization-steering.py" --host 192.168.137.169
```

脚本先在明确确认后记录 3 秒环境噪声，再按机器人视角每 30° 采集一段 8 秒外部
宽带声源。每段都可接受、重采、返回或退出；旧 WAV 不会被覆盖。它只保存本机
`steering-dataset.json` 和六通道 WAV，不启动标定、不提交模型、不改变机器人状态。
完成后自动生成 `steering-analysis.json`，也可单独重新分析：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/analyze-localization-steering.py" `
  "D:/projects/m1-robot/audio_service/data/localization-sessions/<会话目录>"
```

报告按方向、麦克风对和六个频段列出相干性、相对噪声增益、相位拟合时差、残差与
可用性，并汇总每对麦克风的圆周覆盖。该数据属于训练／标定数据，不能作为独立方向
准确率验收。运行时在相邻 30° 实测模板之间沿复相位最短路径插值，并联合电平比
形成 1° 搜索网格；输出同时包含 `sector_deg`、`score_peak_width_deg`、
`uncertainty_kind=score_half_prominence_width` 和 `uncertainty_calibrated=false`。
兼容字段 `angular_uncertainty_deg` 暂时保留且与峰宽相同；它不是统计置信区间、
正确概率或独立准确率声明。
指纹模式使用 12 帧（约 768 ms）频谱累计；只有 SNR、有效频带和指纹得分均通过时，
才允许信号电平从常规 `-62 dBFS` 门限放宽到 `-70 dBFS`，避免全局降门限引入噪声方向。

### 定位稳定性、历史观测与独立验收

profile 模式默认要求连续 2 次新的合格候选确认，legacy 模式仍为 3 次。
信噪比、相关性、削波及方向歧义门槛保留；任何不合格帧都不会变成当前有效角度。
`runtime_policy` 固定公开确认策略、帧数、近期观测最大年龄及当前数据过期阈值。

`recent_observation` 单独保存最近一次可靠测量，默认 3000 ms 后过期。
它始终标为 `is_current=false`，静默和查询不会刷新测量时间；合格冲突候选、
采集断流、模型切换或处理故障会撤销旧方向。Dashboard 明示“当前无新定位；最近
某方向（多久前）”，Agent 的 `m1_locate_sound` 返回 `observation_state=current/recent/unavailable`。
历史观测可辅助判断上一声源，不能当作新测量。乱序、重复、未来和无效采集时间戳
不会回退当前方位；积压帧不会更新新鲜观测。

新的标定验收联合筛选三对时差的主簇，报告内点／异峰比例、不共享音频窗口数和
跨时间段支持度。默认至少 10 个内点、85% 主簇、6 个不重叠窗口以及足够时间覆盖。
仅内点用于新模板，中位数和低 MAD 本身不再足以通过验收。现有模型不被静默修改，
缺少这类支持证据的旧模型公开为 `active_quality.quality=limited`；这与独立准确率不同。

独立实机验收：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/collect-localization-verification.py" `
  --host 192.168.137.169 --room-label lab-a --source-height-m 1.2
python "D:/projects/m1-robot/audio_service/scripts/evaluate-localization-verification.py" <会话目录> `
  --model <采集时冻结版本对应的模型.json>
```

推荐使用上述专用向导：默认以单只外部宽带扬声器覆盖 6 个非训练锚点角、两个距离和两次重复，
每段录音前说明用途、站位与停止方式并等待用户确认。数据固定当前模型/profile/运行策略，WAV
带 SHA256，强制标为 `verification_only/training_allowed=false`，分析器按角度、距离和环境负样本
报告 trial 数、有效输出、误差、误输出及得分峰宽覆盖率。真实准确率结论必须在完成的数据集上给出；
开发录音回放或未完成会话不能替代独立验收。

旧的三粗方向运行态冒烟验收仍可运行：

```powershell
python "D:/projects/m1-robot/audio_service/scripts/calibrate-localization.py" --host 192.168.137.169 --verify --record-raw
```

脚本固定当前模型、profile 和运行策略；每方向默认 2 段，各 8 秒，前后各 3 秒
静默，每段均等用户按回车后倒计时。显式 `--record-raw` 才保存录音，省略时只 GET。
数据标记为 `verification_only/training_allowed=false`，不会调用标定或替换噪声参考。
`verification-summary.json` 分开统计当前定位、候选、历史观测的混淆、无输出率、
静默误输出和首次可靠结果等待时间。窗口存在重叠，统计不能当作独立大样本准确率。
每段开始前按回车才会倒计时并开始采样，此时也可输入 `b` 撤回上一阶段。
每段保存后等待确认：回车保留本段并进入下一段（最后一段为完成验收），`r` 撤销本段并重采，
`b` 撤销本段并返回上一阶段。返回时该上一阶段也需重新采样；第一阶段不能再向前返回。
重采后仍需再次按回车确认开始。撤回用于纠正站位或采集操作失误，旧 WAV、元数据和事件日志均保留，
重采文件使用 `__attempt02` 等后缀；`trials` 保存全部尝试，`withdrawn_attempts` 记录被撤回的尝试数量。
汇总仅统计用户已确认的 `status=completed` 数据，撤回或退出前未确认的数据均标记
`included_in_statistics=false`，不会混入混淆矩阵与误报、无输出统计。
`q` 可在开始前或录完待确认时退出，Ctrl+C 停止本机流程；已启动的短录音按本段设定时长结束。
正在运行的旧脚本需先退出再重新执行原命令，才会使用新交互。

### 实验性几何 SRP-PHAT 与离线对照

常见的阵列定位流程是：同步采集多路声音，计算麦克风对的互相关/互功率谱，
按候选方向预测传播时差，联合各麦克风对的证据，再检查歧义与时间稳定性。
SRP-PHAT 的相位白化减少声音频谱幅度的影响；它仍依赖几何、通道响应、信噪比和环境，
不能靠搜索网格更细来保证真实精度。参考 [Pyroomacoustics SRP 接口](https://pyroomacoustics.readthedocs.io/en/pypi-release/pyroomacoustics.doa.srp.html)
与 [机器人阵列 SRP-PHAT 研究](https://arxiv.org/abs/1812.00115)。

新增 `src/localization/srp_phat.py` 实现 NumPy 频域 SRP-PHAT，`Localizer` 接受
`srp_phat_model` 配置，复用原来的噪声参考、频谱累计、宽带/电平/削波门控、连续确认和失效清空。
旧指纹路径默认保持原有行为。这个入口目前用于离线候选对照，未接入机器人模型提交接口或自动部署。

- 完整 360° 方位搜索；默认 3° 只是步长。
- 在 0–60° 的多个仰角上评分，取每个方位的最佳值；输出仍只有方位，仰角只是诊断，不宣称高度或距离可观测。
- 三对互功率谱联合评分，以跨窗口相干性和噪声支持度加权；至少两对有充分频点证据。
- 显式区分支持不足、得分低、候选歧义、未标定；这些情况不输出有效角度。
- 要求显式三麦坐标和电子通道延时，缺失/非有限/退化几何直接拒绝。模型哈希和门限写入估计器版本。

用户于 2026-11-27 提供声孔近似坐标：背部为原点，左肩 `(0.05,0.03,0)`、
右肩 `(0.05,-0.03,0)` 米，机器人直立时同高，约 1 cm 精度。
已记录在 `config/localization-srp-geometry.candidate.json`。其中电子时延 `[0,0,0]`
是**未验证的实验假设**；声孔不等于胶囊声学中心，机身/频响影响也没有标定。
因此 `deployment_allowed=false`、`accuracy_verified=false`。通用 pending 文件保留空值供后续测量使用。

在 PowerShell 运行下面一行即可对现有手机录音做离线对照；不连接机器人、不播放、不录音。
输出必须是尚不存在的会话外文件，重复运行时更换输出文件名：

```powershell
& 'D:\projects\m1-robot\.test-venv\Scripts\python.exe' -X utf8 -u 'D:\projects\m1-robot\audio_service\scripts\compare-localization-methods.py' --session 'D:\projects\m1-robot\audio_service\data\localization-sessions\20261127T120447.189154Z' --geometry 'D:\projects\m1-robot\audio_service\config\localization-srp-geometry.candidate.json' --allow-partial --output 'D:\projects\m1-robot\artifacts\localization-srp-comparison-user.json'
```

脚本校验原 WAV 哈希和格式、冻结 v3 指纹模型/侧文件/噪声参考/版本；新核心以同一原始录音回放，
不使用测试标签拟合参数。省略 `--geometry` 时仍可回放指纹基线，挑战者会明确标记缺少几何。
已完成会话不必加 `--allow-partial`，但此脚本始终是候选对照，不代替正式验收。
如果新会话尚无本地 `frozen-runtime/`，可传 `--bundle-dir <已归档三文件目录>`，
脚本仍按**当前会话**的冻结身份校验模型、指纹原字节 SHA、噪声 profile 和估计器版本；
不因目录可读就默认模型一致，也不修改源会话。报告记录归档来源，以及逐段输出角度、相对标注的带符号误差与输出时间。
比较报告分别保存 trial 数、有效和无输出窗口、拒绝原因、有效输出条件下的误差、
包含无输出的命中比例、首个输出时间、负样本误输出，以及配置/实现/模型哈希。
对照时两种方法使用同样的频谱累计长度（当前冻结基线为 12 帧、768 ms），避免窗口长短混淆方法比较；两种方法的空间得分和支持度门控仍不同。
重叠 DSP 窗口不是独立样本；两段同点近场手机录音不能证明 1–2 m 人声定位能力。

只有独立实际距离/高度录音证明收益、通道参数和时效检查通过后，才安排运行态集成与部署。

### 频带一致性候选（2026-11-27，未部署）

`config/localization-srp-geometry.consistency-candidate.json` 保留相同声孔坐标、零电子时延假设及门限，
增加 `frequency_consistency: "two_equal_bands_v1"`。原候选与未配置该字段的模型仍走 v1，便于复现。
新候选使用 `geometry-srp-phat-v2` 身份；模型哈希、得分/分差与竞争方向间隔均进入版本标识。

分析频带按算术中点固定分为 `[400,2100)` 与 `[2100,3800] Hz`；分别检查麦对/频点支持。
各子带在全频候选附近 `<25°` 内应有充分得分，且不能被 `>=25°` 的候选以超过原 `.05` 分差压过。
支持不足、局部得分不足或冲突分别报告 `srp_band_support`、`srp_band_low_score`、`srp_band_conflict`。
这些情况清空当前稳定性状态，不把结果改成前方；仰角仍仅是搜索中的干扰变量。

分频带空间谱有研究先例（[Grondin 等，2019](https://sls.csail.mit.edu/publications/2019/Grondin_Interspeech-2019.PDF)），
本项目的这条拒绝规则是工程启发式，并非统计置信度或定位正确性保证。两个频段同时支持的反射或模型错误仍可能通过。
设计在改后回放之前固定于 `artifacts/localization-srp-consistency-20261127/design.json`，不按验收标签搜索频段/门限。

实录诊断表明低频与高频会分别支持前方和后方；左右肩麦对在正前/正后假设下都接近零时差，
总支持度不能直接当成前后判别证据。新规则旨在拒绝这种矛盾，可能损失本来方向接近标注的输出。
所有已检查录音的改后回放只作为回归，不是新的独立验收；还需分析频率相关通道/机身/环境模型失配，
不能用统一角度补偿、忽略失败样本或增加小数位来宣布问题解决。

固定候选回归见 `artifacts/localization-srp-consistency-20261127/summary.json`：
2 m 的反向输出 25→0，但并未产生正确的 2 m 方向；1 m 有效输出 382→323，旧近场输出不变。
缓存优化保持评分/诊断逐值一致，总 steering 缓存含两半副本限制为 32 MiB；该配置实际约 16.73 MiB。
Windows 本机 12 帧窗口、预热后 100 次处理 P95 约 36.96 ms，无一次超过 64 ms，
但首次评分约 200 ms；不是机器人实时性验收，正式运行前仍需考虑启动预热并测量实机预算。

后续机器人合成基准已执行（`artifacts/localization-robot-budget-20261127/`）：
新增可复用 `scripts/benchmark-localization-srp.py`，有限帧、纯合成、无设备采集。
仅 SRP 路径把 GCC 原始诊断改为指定滞后的等价逆 DFT 求值（额外缓存最多 4 MiB，超限回退 FFT），
同时允许 `SrpPhatModel.score(..., details_for_best_only=True)` 只构造最终候选诊断，完整候选得分不变。
默认 scorer API 仍返回各方向详细结果，指纹路径不使用上述优化；现有完整实录对照的输出/拒绝结果完全相同。
最终实机普通优先级下预热 100 帧 P95 59.13 ms、3 帧超过 64 ms，冷启动约 406 ms，
尚不是持续实时性或正式部署验收。基准期间服务均保持健康，模型未替换。

`scripts/audit-localization-channel-response.py` 对旧开发集做留一方向圆周相位检验，
不读手机验收集，不把拟合的电子时延/极性当实测。当前证据不支持直接套用固定通道补偿。
机器人机身上的传播响应可能偏离自由场，相关研究见
[Ogawa 等，EUSIPCO 2009](https://www.eurasip.org/Proceedings/Eusipco/Eusipco2009/contents/papers/1569192910.pdf)；
这不证明本机反转的物理原因。当前最小现场对照及开发/验收隔离见 `FIELD_TODO.md` 和采样计划说明。
