# 音频服务（`audio_service`）实现

[`audio_service/`](../../audio_service/README.md) 全部为本项目自研，用于在厂家 `media_audio` 之上提供稳定的全双工麦克风分发、实时播报与 TTS 仲裁、厂家提示音拦截、声纹识别与自学习，以及多麦克风声源定位。

## 1. 三进程拆分与内部通道

`audio_service` 由 [`scripts/run.sh`](../../audio_service/scripts/run.sh) 依次拉起三个只监听 `127.0.0.1` 的 FastAPI/Uvicorn 进程，并用两条本机 UDP 通道做低开销跨进程协作：

| 进程 | 入口 | 端口 | 职责与隔离原因 |
| --- | --- | --- | --- |
| **主服务 / 输出 / 域桥** | [`src/main.py`](../../audio_service/src/main.py) | `8091` | ROS Domain 43 ↔ 0 域桥、厂家事件拦截、播放仲裁、实时 24k→48k 输出、DashScope TTS 队列、`:8095` HTTP 代理 |
| **独立采集 / 声纹服务** | [`src/input_main.py`](../../audio_service/src/input_main.py) | `8093` | 独立 ROS 节点订阅麦克风流、双讲回声抑制、`/ws/audio/input` 分发、讲话轮次与声纹识别；避免 TTS 解码/重采样/ROS 域桥负载阻塞上行采集与插话打断 |
| **声源定位服务** | [`src/localization_main.py`](../../audio_service/src/localization_main.py) | `8095` | **无 ROS、无云端密钥**，以 `nice -n -10` 直读 ALSA `dsnoop` 6 通道原始音频，满足 64 ms 严格周期；该进程异常或关闭只令定位接口返回 503，不影响对话和播报 |

两条本机 UDP 通道：
- **`127.0.0.1:19094`（`M1ER`）**：`:8091` 的 `EchoReferenceSender` 将已发布的 48 kHz 立体声实时播报降采为 16 kHz 单声道 20 ms 帧发给 `:8093` 的 `EchoSuppressor`。
- **`127.0.0.1:8096`（`MAW1`）**：当 `:8093` 启用 `x5_bpu_campplus` 且 `:8095` 激活 v3 指纹校准并开启 `shared_speaker_window` 时，`:8095` 向 `:8093` 推送 512 ms 通道 0 原始语音窗，用于带方向的低延迟声纹候选。

```mermaid
flowchart LR
    MA["厂家 media_audio\n(ROS Domain 43)"] <-->|"MediaAudioDomainBridge\n& VendorEventBridge"| MAIN["main.py :8091\n输出仲裁 / TTS / 实时播放"]
    MAIN -->|"ROS Domain 0\n/audio/capture_pcm"| IN["input_main.py :8093\n采集重分块 / 双讲抑制 / 声纹"]
    MAIN -->|"UDP :19094\n回声参考帧"| IN
    ALSA["ALSA dsnoop\n6ch 16kHz"] --> LOC["localization_main.py :8095\n声源定位与校准"]
    LOC -.->|"UDP :8096\n512ms 共享窗"| IN
    LOC -->|"0.3s 轮询播报状态"| MAIN
```

## 2. ROS Domain 43 ↔ 0 域桥与厂家事件拦截

厂家 `media_audio` 运行在私有 ROS 域 `43`，而机器人主业务与自研服务运行在域 `0`。两个组件协同完成跨域隔离与接管：

- **[`MediaAudioDomainBridge`](../../audio_service/src/media_audio_domain_bridge.py)**：在 `:8091` 中创建域 43 独立 `RosRuntime`，双向转发核心话题（43→0：`/audio/capture_pcm`、`/audio/capture_pcm_origin`、`/audio/speaker_pcm_status`、`/audio/play_tts_react`；0→43：`/audio/speaker_pcm`、`/audio/play_tts`、`/audio/speaker_control`、`/SystemWiFiStatus`），并用非阻塞 `Future`（3s 超时）代理 `/audio_enable`、`/speaker_volume_control`、`/audio/set_mode_*` 等服务。
  - **刻意不透传两类话题**：`/audio/kw_detect` 默认不转发（无云端对话插件时转发会令厂家业务节点因未声明 `ws_connected` 异常退出）；`/audio/speaker_pcm_interrupt` 交由 `VendorEventBridge` 独占拦截。
- **[`VendorEventBridge`](../../audio_service/src/vendor_event_bridge.py)**：订阅域 0 的 `/audio/speaker_pcm_interrupt`，将 17 个厂家预置提示音 ID（如摔倒恢复、起立失败、缺地图、接入充电器等）映射为结构化 `vendor_audio_event`，经 `WS :8091/ws/vendor/events` 询问已连接的 Agent（决策超时 `1.5 s`，Agent 心跳超时 `5.0 s`）：
  - 若 Agent 回复 `agent` 或 `ignore`，则拦截原提示音，并在域 0 的 `/audio/speaker_pcm_status` 发布合成完成信号 `1`，让厂家行为树继续推进。
  - 若 Agent 回复 `play_vendor`，或 Agent 未连接/超时/异常，则 **fail-safe** 直接把原始 `audio_id` 转发到域 43 由厂家播报。

## 3. 麦克风采集与分发流水线

[`AudioGateway`](../../audio_service/src/audio_gateway.py)（同时部署在 `:8091` 与 `:8093`，Agent 默认连接隔离后的 `:8093`）实现从 ROS 话题到多消费者的无阻塞流水线：

1. **[`RosCaptureSubscriber`](../../audio_service/src/input/ros_capture.py)**：订阅 `/audio/capture_pcm`（`sensor_msgs/Image`，编码 `pcm_16000_16_1`），仅校验字节布局与时间戳连续性，写入容量 32、满时丢旧帧的 `IngressQueue`，通过 `call_soon_threadsafe` 唤醒 asyncio 循环，不阻塞 ROS 回调线程。
2. **[`Rechunker`](../../audio_service/src/input/rechunker.py) 与采样时钟重锚**：把厂家 ~64 ms（1024 采样）包重切为精确 **20 ms（320 采样 / 640 字节）** 帧，按 +20 ms 递增单调采样时钟，仅在漂移超过 `+100 ms` 或 `-250 ms` 时重锚并标记 `discontinuity=True`。
3. **双讲抑制钩子**：`:8093` 在此处调用 `EchoSuppressor.process()`（`:8091` 不启用）。
4. **[`RingBuffer`](../../audio_service/src/input/ring_buffer.py) 与 [`CaptureTimingIndex`](../../audio_service/src/input/capture_timing.py)**：保留 5 秒（250 帧）PCM 预滚缓冲供新会话回补；同时维护 10,000 帧纯元数据时间索引（不存 PCM），为声纹与靠近模块提供可审计的单调/墙钟时间界。
5. **[`AudioBus`](../../audio_service/src/input/audio_bus.py) 与 [`SessionManager`](../../audio_service/src/sessions/session_manager.py)**：支持三种按订阅者隔离的背压策略——`latest`（只留最新帧，默认用于电平与普通 WS）、`drop_oldest`（满时丢旧帧，用于连续对话流与声纹处理器）、`fail_on_gap`（溢出或跳序立即抛 `AudioGapError`，用于严谨 ASR/TSE 会话）。外部处理器只需实现 [`AudioProcessor`](../../audio_service/src/processors/base.py) 接口并向 `SessionManager` 注册。

## 4. 播放仲裁、实时输出与双讲抑制

- **播放租约仲裁（[`PlaybackArbiter`](../../audio_service/src/playback_arbiter.py)）**：独占保护 `/audio/speaker_pcm`，优先级严格为 **`tts_normal` (10) < `realtime` (20) < `tts_high` (30)**。高优先级抢占时会取消当前租约并等待释放；实时输出调用 `acquire(wait=False)`，可抢占普通 TTS，但遇另一实时流或高优 TTS 时直接返回 409 `speaker_busy`。
- **实时播报（[`RealtimeOutputService`](../../audio_service/src/realtime_output.py)）**：接收 `WS :8091/ws/audio/output`（支持 `output_prepare` 预连接与 `POST /api/audio/output/cancel` 带外取消），在工作线程中用 C 实现的 `audioop.ratecv` + `audioop.tostereo` 将 24 kHz 单声道转为 48 kHz 立体声，经字节受限缓冲（384 KB ≈ 2s）按 120 ms 分块、领先 2 块的节奏经 [`RosPcmPublisher`](../../audio_service/src/ros_pcm_publisher.py) 发往 `/audio/speaker_pcm`，落后过多时前移参考起点避免突发加速，末尾排空 0.4 s。
- **批量 TTS（[`TtsService`](../../audio_service/src/tts_service.py)、[`PlaybackQueue`](../../audio_service/src/queue_manager.py)、[`DashScopeProvider`](../../audio_service/src/dashscope_provider.py)、[`AudioConverter`](../../audio_service/src/audio_converter.py)）**：支持容量 8 的队列与 `client_request_id` 600 秒幂等去重；调用 DashScope `qwen-audio-3.1-tts-flash` 后，以清洗过 `LD_LIBRARY_PATH` 的 `ffmpeg` 子进程解码为 48 kHz 立体声（避开 ROS 动态库冲突）并按 60 ms 分块发布。任务状态依次为 `queued → synthesizing → decoding → publishing → waiting_playback → succeeded / failed / cancelled`。
- **全双工双讲抑制（[`EchoSuppressor`](../../audio_service/src/echo_suppression.py)）**：当前实现为**轻量双讲门控**（非全自适应线性 AEC），只对接实时播放参考帧（不接批量 TTS）。收到 UDP `19094` 参考帧后，在 `250 ms ± 80 ms` 延迟窗口内用 `audioop.findfactor` 搜寻最佳相关性与回声增益；仅在强相关回声帧上慢更新 `echo_gain`（初值 0.12），当残差/麦克风 RMS 连续 3 帧超过预测回声 + 6 dB（且 ≥ 400）时判定为近端插话并保持透传 500 ms，否则按 15 dB 衰减。

## 5. 声纹识别与防漂移自学习

声纹链路全部运行在 `:8093`（[`speaker_identity.py`](../../audio_service/src/speaker_identity.py)、[`speaker_learning.py`](../../audio_service/src/speaker_learning.py)、[`processors/speaker_identity.py`](../../audio_service/src/processors/speaker_identity.py)）：

- **默认运行模式**：[`run-input.sh`](../../audio_service/scripts/run-input.sh) 默认 `AUDIO_INPUT_SPEAKER_MODE=auto`。仓库当前 [`config/speaker.json`](../../audio_service/config/speaker.json) 使用 `x5_bpu_campplus`，因此进入 `identity` 模式；切换到 CPU `sherpa_onnx_campplus` 时，`auto` 会降级为 `timing_only`，只输出讲话起止与 `CaptureTimingIndex` 时序。
- **双推理后端**：支持 CPU `sherpa_onnx_campplus`（最小有效语音 1000 ms）与地瓜 X5 BPU [`X5CampPlusSpeakerProvider`](../../audio_service/src/speaker_bpu.py)（`ctypes` 调用 `libdnn.so` + 80 维 Fbank，输出 192 维 L2 归一化嵌入，最小语音 500 ms），均在单工作线程内串行执行。
- **分段、质检与匹配**：采用自适应底噪能量 VAD（抑制帧不可用），3 帧起段、500 ms 静音或 12 s 上限结段；起段确认前的有效语音帧会随预滚一并保留。先过质量门（拒绝纯播报期、削波 >1%、SNR <8 dB）；不足模型最小时长的单轮直接标记 `insufficient_audio`，**绝不跨说话轮次拼接 PCM**。完整话轮余弦匹配门槛为 `0.55`，用于注册、学习、身份查询和诊断，不控制实时对话。实时听取目标使用 512 ms 窗口，静音期窗口由声源定位服务提供并带方位，机器人播报期间由双讲抑制后的近端语音生成且不带方位。音频服务以单一 `0.50` 门槛发布或拒绝目标候选，不要求分差或下游二次确认。对话流只回放成功目标窗口覆盖的缓存，不会补送窗口前的未知说话人音频。
- **防漂移自学习（`SpeakerLearning`）** 只保存声纹向量和元数据，不保存原始 PCM。正式档案保存在 `data/speakers.json`（`0600`）。所有样本要求单轮、零播报帧、削波 ≤0.1%。已有档案增强仍要求 ≥800 ms、SNR ≥15 dB。
  - **自动增强**：高置信且高间隔的已验证说话人以 ≤0.10 权重做 EMA 更新，若相对初始 `anchor_embedding` 余弦相似度低于 `0.90` 则拒绝更新防漂移，并保留最近 5 版支持接口回滚。
  - **自动注册** 使用 ≥600 ms、SNR ≥10 dB、已有档案最高相似度 ≤0.45 的陌生人样本。与候选组归一化平均向量的余弦相似度须 ≥0.50，存在第二组时须领先 ≥0.05。同组有效语音边界须相隔 ≥400 ms。满 3 段且累计 ≥4 秒后，再检查中心与已有档案的相似度，合格后创建 `guest-<hex>`。
  - **临时身份** 随未确认的语音轮次返回 `candidate_id`，仅供比较，不能用于姓名确认或锁定。候选向量和元数据异步保存在 `data/speakers.candidates.json`（`0600`），重启后恢复，距最后一次收样满 24 小时过期。历史轮次中的临时编号随轮次记录保留。
  - **姓名绑定**：`bind_identity` 通过 `claim_id` 幂等绑定服务端已观测的 `speaker_turn_ids`，拒绝覆盖已命名档案。

实时门控、完整话轮身份、档案学习和 Agent 工具之间的边界见[说话人身份与听取目标](speaker-identity-and-listening.md)。

## 6. 声源定位服务（:8095）

[`localization_main.py`](../../audio_service/src/localization_main.py) 与 [`src/localization/`](../../audio_service/src/localization/service.py) 构成独立定位子进程：

- **硬件直采**：[`AlsaSharedCapture`](../../audio_service/src/localization/capture.py) 通过 `ctypes` 直接读取 ALSA `dsnoop`（`m1_shared_capture`，16 kHz 6 通道，64 ms/块），抽取 `[0, 2, 3]` 对应后/左肩/右肩三麦，并在机器人播报及 0.8 s 尾音期内自动屏蔽定位输出（通过轮询 `:8091/api/audio/playback` 判定）。
- **默认与可选算法**：
  - **默认启用 `Localizer`（[`dsp.py`](../../audio_service/src/localization/dsp.py)）**：结合预先建模的环境噪声谱（`noise_profile.py`，SHA-256 绑定）做互谱/广义互相关定位；无校准文件时处于 `uncalibrated` 状态，支持三版校准格式——v1 前向经验模板、v2 2D 几何拟合（[`geometry_calibration.py`](../../audio_service/src/localization/geometry_calibration.py)，Huber IRLS）、v3 经验互谱指纹（`fingerprint.py`）。
  - **可选 `VendorDoa`（[`vendor_doa.py`](../../audio_service/src/localization/vendor_doa.py)）**：默认关闭；开启时校验硬件版本与 `.so` 哈希后调用厂家 `libduerwen_wakeup_DOA.so`，按分段角度修正输出连续 DOA。
  - **实验模型**：[`SrpPhatModel`](../../audio_service/src/localization/srp_phat.py)（400–3800 Hz 可靠性加权 SRP-PHAT + 子带一致性否决）与 [`GeometryFingerprintFusionModel`](../../audio_service/src/localization/fusion.py)（低频几何与指纹融合），当前配置默认不激活。

## 7. 核心文件速查

| 关注点 | 文件 |
| --- | --- |
| 三进程入口与脚本 | [`main.py`](../../audio_service/src/main.py)、[`input_main.py`](../../audio_service/src/input_main.py)、[`localization_main.py`](../../audio_service/src/localization_main.py)、[`scripts/run.sh`](../../audio_service/scripts/run.sh)、[`scripts/run-input.sh`](../../audio_service/scripts/run-input.sh) |
| 域桥与厂家事件 | [`media_audio_domain_bridge.py`](../../audio_service/src/media_audio_domain_bridge.py)、[`vendor_event_bridge.py`](../../audio_service/src/vendor_event_bridge.py) |
| 采集与分发 | [`audio_gateway.py`](../../audio_service/src/audio_gateway.py)、[`input/ros_capture.py`](../../audio_service/src/input/ros_capture.py)、[`input/rechunker.py`](../../audio_service/src/input/rechunker.py)、[`input/audio_bus.py`](../../audio_service/src/input/audio_bus.py)、[`input/capture_timing.py`](../../audio_service/src/input/capture_timing.py)、[`sessions/session_manager.py`](../../audio_service/src/sessions/session_manager.py) |
| 输出与双讲抑制 | [`playback_arbiter.py`](../../audio_service/src/playback_arbiter.py)、[`realtime_output.py`](../../audio_service/src/realtime_output.py)、[`tts_service.py`](../../audio_service/src/tts_service.py)、[`ros_pcm_publisher.py`](../../audio_service/src/ros_pcm_publisher.py)、[`echo_suppression.py`](../../audio_service/src/echo_suppression.py) |
| 声纹与自学习 | [`speaker_identity.py`](../../audio_service/src/speaker_identity.py)、[`speaker_learning.py`](../../audio_service/src/speaker_learning.py)、[`speaker_bpu.py`](../../audio_service/src/speaker_bpu.py)、[`processors/speaker_identity.py`](../../audio_service/src/processors/speaker_identity.py)、[`config/speaker.json`](../../audio_service/config/speaker.json) |
| 声源定位 | [`localization/capture.py`](../../audio_service/src/localization/capture.py)、[`localization/service.py`](../../audio_service/src/localization/service.py)、[`localization/dsp.py`](../../audio_service/src/localization/dsp.py)、[`localization/vendor_doa.py`](../../audio_service/src/localization/vendor_doa.py)、[`localization/srp_phat.py`](../../audio_service/src/localization/srp_phat.py)、[`config/localization.json`](../../audio_service/config/localization.json) |
