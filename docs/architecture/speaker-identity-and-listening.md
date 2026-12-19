# 说话人身份与听取目标

本文说明 M1 的声纹身份、持续听取目标、实时对话门控、声源转头和档案学习如何协作。它们共享 CAM++ 嵌入模型，但服务于不同问题，不能互相替代。

## 概念边界

| 概念 | 回答的问题 | 数据与时效 | 使用方 |
| --- | --- | --- | --- |
| 话轮身份 | “这句话是谁说的” | 完整语音段结束后生成，绑定具体 `speaker_turn_id` | `m1_get_speaker`、姓名绑定、学习与诊断 |
| 听取目标 | “机器人现在只听谁” | 持久保存一个已登记 `speaker_id`，直到显式清空 | `m1_get_listening_target`、`m1_set_listening_target` |
| 实时目标候选 | “当前 512 ms 是否来自听取目标” | 流式短窗口，过期即失效 | 对话音频门控、带方位的声源转头 |
| 声纹注册 | “为谁建立或更新档案” | 多段高质量语音及嵌入向量 | `m1_manage_speaker`、自动注册与自动增强 |
| 姓名绑定 | “这个声纹档案叫什么” | 将本人明确自报的姓名绑定到已观测话轮 | `m1_bind_speaker_identity` |

“我是谁”查询当前话轮身份。“现在只听谁”查询持续听取目标。“我叫小明”绑定姓名。“记住我的声音”启动声纹注册。这四类意图分别使用专用工具。

## 运行数据流

```mermaid
flowchart LR
    MIC[麦克风 20 ms 帧] --> RAW[原始唤醒流]
    RAW --> KWS[本地唤醒词检测]
    MIC --> VAD[讲话分段与完整话轮身份]
    MIC --> WIN[512 ms 实时声纹窗口]
    TARGET[持久听取目标] --> WIN
    WIN --> CAND[localized_candidate]
    CAND --> GATE[对话音频门控]
    CAND --> GAZE[带方位声源转头]
    GATE --> CLOUD[实时对话模型]
    VAD --> QUERY[身份查询、姓名绑定与学习]
```

端侧 Agent 在休眠和对话之间切换两条互斥输入连接。

- 休眠时连接 `speaker_filter=raw`。PCM 只送本地唤醒词检测器，其转发回调为空，原始声音不会进入实时对话模型。
- 唤醒后关闭原始流并连接 `speaker_filter=selected`。未设置听取目标时，音频直接通过；设置目标时，由 8093 的流式门控决定哪些帧携带真实 PCM。
- 回到休眠时重新切换到原始唤醒流。任何说话人都可以说唤醒词，持续听取目标只约束唤醒后的对话和带方位转头。

## 512 ms 实时目标候选

正常聆听时，声源定位服务通过内部 UDP `MAW1` 向声纹服务发送 512 ms 单通道窗口，同时提供水平声源方位。机器人播报期间声源定位暂停，`EchoSuppressor` 将确认的近端插话状态写入音频帧，声纹服务据此构造无方位的 512 ms 窗口。这使目标说话人可以在机器人播报时打断，又不会用缺少方向的窗口控制头部。

声纹服务只与当前听取档案比较，余弦门槛由 `localized_candidate_threshold` 配置，当前为 `0.50`。实时候选不要求领先第二名的分差，也不等待连续窗口确认。事件发布后由两个消费者直接使用。

- `TargetSpeakerStreamGate` 控制 `speaker_filter=selected` 的对话音频。
- `SoundGazeController` 只在候选带有效方位时驱动头部。

## 对话音频门控

设置听取目标后，门控仍按 20 ms 节奏向实时模型发送音频。尚未确认目标时发送等长零 PCM，保持云端时间轴连续并允许话轮及时结束。目标窗口通过后，只释放该 512 ms 窗口覆盖的缓存，窗口之前的未知说话人音频不会补送。

候选持续确认期间发送真实 PCM。出现明确的非目标窗口或超过候选确认时限后，门控立即恢复零 PCM；同一讲话段稍后重新命中目标时可以再次放行。完整话轮身份和 provisional 身份不参与实时放行或否决。

听取目标在声纹服务启动时先于模型加载恢复。如果目标仍存在而模型加载失败，门控不会退回听所有人，避免把未知说话人的音频发送到对话链路。

## 完整话轮身份与学习

讲话分段采用自适应能量 VAD。完整话轮按余弦相似度选择第一名，达到其档案门槛（默认 `0.55`）即确认身份，分差只作记录。给已识别档案绑定姓名时仍要求分差达到 `binding_min_margin`（默认 `0.04`）。自动注册与增强沿用各自的规则。完整话轮结果不控制已经发生的实时对话。

每段语音独立识别。语音太短时返回 `insufficient_audio`，不会拼接下一轮的 PCM。声纹状态保留 `evidence.cross_turn_aggregation_enabled=false`，不再报告跨轮缓存时长、轮数或拼接参数。

自动学习保存嵌入向量和样本统计，不保存原始 PCM。按仓库的 `audio_service/config/speaker.json`，自动注册要求同一陌生候选至少 3 个合格语音段，累计有效语音不少于 4 秒。自动增强受锚点相似度、冷却时间、样本质量和更新权重约束。

## 持久状态与接口

| 接口或文件 | 作用 |
| --- | --- |
| `PUT /api/speakers/listening-target` | 在声纹服务中保存或清空持续听取目标 |
| `GET /api/speakers/listening-target` | 读取声纹服务的目标和启用状态 |
| `GET/PUT /api/audio/sound-gaze/target` | Dashboard 同步听取目标与声源转头目标，并返回可选档案 |
| `data/speaker-listening-target.json` | 声纹服务持久目标，运行数据，不进入 Git |
| `data/speakers.json` | 声纹档案与嵌入向量，权限 `0600`，不进入 Git |
| `m1-speaker-turns.json` | Agent 的话轮身份投影，供前台写入、后台只读查询 |

高频实时候选不会写入 `m1-speaker-turns.json`。只有服务状态、档案变化、完整话轮开始/结束及最终身份会更新投影，避免同步文件写入阻塞实时交互。

## 部署与验证边界

仓库默认 provider 为 `x5_bpu_campplus`，模型路径为 `/userdata/audio_service/models/speaker/campplus-x5-bpu-200.bin`。BPU 模型、厂家 `libdnn.so` 和提供 `kaldi_native_fbank` 的 Python 包属于设备运行环境，不随源码仓库发布。

服务就绪、工具路由和识别准确率需要分别验证。`GET /api/speakers/status` 的 `ready: true` 只说明模型可运行；工具调用成功只说明链路接通。准确率必须使用独立标注的正负样本报告样本数、漏识别和误识别，不能由少量交互体验推断。

实现入口见[声纹服务](../../audio_service/src/speaker_identity.py)、[实时门控](../../audio_service/src/speaker_gate.py)、[音频流路由](../../audio_service/src/api/audio_routes.py)、[声源转头](../../dashboard/src/sound_gaze.py)和[Agent 工具](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)。
