# Dashboard 与运动/交互控制（`dashboard`）实现

[`dashboard/`](../../dashboard/README.md) 全部为本项目自研，监听 `127.0.0.1:8080`。它既是机器人状态的聚合网关和网页控制台，也是**所有机器人动作、主动靠近、声源转头和头部控制的安全仲裁层**——端侧 Agent 与浏览器都只通过 Dashboard 间接访问厂家控制接口。

## 1. 状态聚合、按需推流与服务代理

[`main.py`](../../dashboard/src/main.py) 在启动时装配 `ROSCollector`、`StateStore`、`SystemMonitor`、`MotionController`、`MotionSequenceController`、`ApproachController`、`SoundGazeController`、`HeadTrackingController` 以及各下游 HTTP/WS 代理（`:12321`、`:8091`、`:8092`、`:8093`、`:8095`）：

- **[`ROSCollector`](../../dashboard/src/ros_collector.py)** 在独立线程 `ros2-readonly` 中运行 `zeroth_dashboard` 节点，订阅运动学、IMU、电量、头姿、底座反馈、故障、LiDAR、相机与厂家业务状态，并向厂家业务、表情和头部控制话题发布命令。
  - `ROSCollector` 在首个浏览器观看者进入时按需订阅 `/camera/image_jpeg`，最后一个观看者离开后释放订阅。浏览器通过 `GET /api/camera/stream` 接收有界发送的 MJPEG 流；`GET /api/camera/frame` 保留给一次性客户端，并在需要时短暂启用订阅。麦克风 PCM 由 `audio_service` 接入，Dashboard 通过音频服务提供浏览器监听。
- **[`StateStore`](../../dashboard/src/state.py)**：线程安全遥测中心。保存 60 秒关节/IMU 环形历史与 6 小时电量记录（启动时从厂家 `/userdata/log/business/business_task_plugin.log` 预热历史曲线并估算充电速率/剩余时间），严格区分小车通信连通与 `/BusinessAppRpt_topic` 上报的 `is_on_car` 装车态，并分离声学 DOA（`audio_source_localization`）与厂家视听极坐标目标（`audio_visual_target`，1.5 s TTL）。
- **单次序列化按需广播**：`_state_broadcast_loop()` 仅在 `/ws/state` 客户端数 `> 0` 时以 10 Hz 在工作线程序列化一份共享 JSON，再通过条件变量广播给全部网页客户端，无客户端时零开销。
- **审计与宿主监控**：[`ControlAudit`](../../dashboard/src/control_audit.py) 将所有动作与头部指令追加写入轮转 JSONL（`logs/motion_control.jsonl`）；[`SystemMonitor`](../../dashboard/src/system_monitor.py) 以 1 Hz 采集 CPU/内存/磁盘/温度/网卡与 X5 BPU 指标；[`AudioAgentStatus`](../../dashboard/src/audio_agent_status.py) 接收端侧 Agent 每 2 秒的心跳（6 秒判陈旧）。

## 2. 运动控制、安全准入与底座仲裁

### 能力目录与双传输（[`vendor_commands.json`](../../dashboard/config/vendor_commands.json)、[`vendor_control.py`](../../dashboard/src/vendor_control.py)）

- `vendor_commands.json` 声明 26 个动作及其 `interaction`（`hold / trigger / toggle / workflow`）、`required_state`、`forbidden_state` 与 `dashboard_enabled` 开关（如 `rotate_left / rotate_right` 在 `is_on_car: true` 时禁用；`enter_follow`、`self_introduction` 等默认关闭并返回 403）。
- **双传输通道**：大多数动作经 [`VendorControlClient`](../../dashboard/src/vendor_control.py) 请求厂家 `127.0.0.1:12321`（**每次请求新建短连接**，防止慢动作阻塞急停）；`get_off_car` 与 `off_charger` 走 `business_app_topic` 发布 JSON 指令到 `/BusinessAppReq_topic`（刻意避开厂家 HTTP `GET_OFF_CAR` 仅解锁腿部步态的行为）。

### 无阻塞急停抢占与动作确认（[`motion_control.py`](../../dashboard/src/motion_control.py)、[`motion_state.py`](../../dashboard/src/motion_state.py)、[`motion_sequence.py`](../../dashboard/src/motion_sequence.py)）

- **底座仲裁（`BASE_GATE_LOCK` + `BASE_CONTROL_EPOCH` + `BASE_CONTROL_LOCK`）**：
  - 手动动作、动作序列与主动靠近共享底座控制权；若外部厂家 FullPlan 或 `business.in_audio_track` 占用底盘，拒绝手动命令（409 `approach_control_owned`）。若本服务的主动靠近正在运行，新手动命令会先同步取消靠近并要求原生停止与物理停稳均确认后再执行。
  - **急停优先**：`_base_stop()` 直接递增 `BASE_CONTROL_EPOCH` 与 `BASE_STOP_INFLIGHT` 计数，无需等待慢锁即可抢占排队中的启动请求，并行取消序列、异步取消靠近、下发 `MOTION_STOP / EMERGENCY_STOP` 并关闭头部跟随。
- **厂家受理与物理观测解耦（`MotionState`）**：动作状态机依次经历 `created → sending → vendor_accepted → observing → observed_running → observed_stopped → completed`（以及各类失败终态）。`MotionController` 10 Hz 巡检线程依据 ROS 轮速、步态、线/角速度与关节增量确认动作确实启动并在 0.6 s 静止后完成；`return_to_charge` 等工作流额外校核业务回报与失败条件。
- **定时、按距离移动与动作序列**：`hold` 移动限制 `200 ms–10 s` 到时自动发 `MOTION_STOP`；`distance_m`（0.05–3.0 m，仅前进/后退）要求小车里程反馈新鲜（≤ 0.5 s）并按左右轮增量均值停车（暂用 `0.001 m/count`，标定标志 `scale_verified: false`）。[`MotionSequenceController`](../../dashboard/src/motion_sequence.py) 在独立线程串行执行 2–8 步，以 10 Hz 等待每步进入终态，任一步失败即终止剩余步骤。

## 3. 主动靠近控制器与双隔离 ROS 节点

业务链路与实机验收范围见[前半球呼叫者主动靠近 V2](caller-prelock-v2.md)，此处说明代码内部架构：

### 双隔离 ROS 节点（[`approach_ros.py`](../../dashboard/src/approach_ros.py)）

为避免高带宽 LiDAR、TF 和地图回调饿死底盘安全监控，[`ApproachRosTransport`](../../dashboard/src/approach_ros.py) 在独立 `rclpy.Context` 中拆出**两个互不阻塞的节点与执行器**：
1. **几何节点（`dashboard_approach_*`）**：订阅 `/HardwareLidar_topic`、`/camera/camera_info`、`/tracked_pose`、`/map`、`/audio_track/odom_combined`，管理 `/start_to_navigation` Action、`tf2` 缓冲，以及 LiDAR 断流超 0.8 s 自动调用 `/lidar_enable` 恢复。
2. **安全反馈节点（`dashboard_approach_feedback`）**：专职订阅 `/HardwareVehicleFeedback_topic`、`/HardwareHeadPosition_topic`、`/BusinessAppRpt_topic`，并以 1 Hz 轮询 `/business/get_parameters`（`is_on_car / is_on_charger / is_charging / in_audio_track / is_lift` 等 7 个参数，连续 3 次超时自动重建客户端）。

### 厂家会话传输与靠近状态机（[`interaction_ros.py`](../../dashboard/src/interaction_ros.py)、[`approach_person.py`](../../dashboard/src/approach_person.py)）

- **[`VendorInteractionSessionTransport`](../../dashboard/src/interaction_ros.py)**：管理厂家 FullPlan Action `/start_to_audio_track`（`task=1`），并行请求 `/audio_track/follow_polar_control` 与 `/inform_perception` 激活目标和规划感知。传输层订阅 `/tof_selected`，只把本轮请求后到达的新点云视为规划感知已就绪；清理时将自己启动的规划感知恢复为 `STANDBY`。同时订阅 `/audio_track/polar_target`、`/vision/follow_detect_result` 及动作状态，并识别外部占用。
- **[`ApproachController`](../../dashboard/src/approach_person.py) 状态机**：

```mermaid
stateDiagram-v2
    [*] --> acquiring
    acquiring --> warming : prepare_perception
    warming --> acquiring : 预热 0.3s 完成
    acquiring --> starting : 获得有效目标
    starting --> approaching : FullPlan / Navigation 受理
    approaching --> stopping : 到达(反馈11) / 丢目标(12) / 超时 / 超程 / 取消 / 安全拦截
    stopping --> arrived : 原生停止 + 物理停稳
    stopping --> cancelled : 取消且停稳
    stopping --> failed : 异常原因且停稳
    stopping --> stop_unconfirmed : 超 4s 未确认停稳\n触发急停并锁存 stop_fault
```

- **默认目标来源**。`current_view` 请求使用 `vendor_polar`。控制器直接从厂家会话读取 `/audio_track/polar_target`，要求距离为正、目标在任务创建后更新且数据年龄不超过 1 秒。默认靠近不加载显式搜索策略，也不启动本地视觉与雷达联合观测线程。采集方法见[按需采集本地感知记录](caller-prelock-v2.md#按需采集本地感知记录)。
- **独立安全监督**：持续核对装车/充电/举升状态、车轮反馈新鲜度（≤ 700 ms）、最长运行时间（15 s）、最大行程（3.0 m，结合 `/audio_track/odom_combined` 与保守速度上界）以及目标新鲜度（启动静止期给 2.0 s 宽限以容忍厂家视觉瞬时重启）。
- **双线程独立停车与停稳证据**：`_request_stop()` 并发在两个线程调用 `MOTION.stop()` 与 `session.stop_interaction()`，避免厂家 Action 取消卡住底盘刹车；`_settle()` 要求 `APPROACH_ROS.fresh_stopped()` 连续收集 ≥ 3 帧静止轮速（跨越 ≥ 0.5 s、零里程变化、零故障）才确认停稳。若 4 秒内无法确认，进入 `stop_unconfirmed`、触发急停并锁存 `stop_fault` 禁止后续启动。
- **辅助与只读诊断模块**：[`ApproachHeadFollow`](../../dashboard/src/approach_head_follow.py) 在 `approaching` 阶段根据 `/vision/follow_detect_result` 做偏航居中跟随；[`ApproachPerception`](../../dashboard/src/approach_perception.py)、[`PersonFusion`](../../dashboard/src/person_fusion.py)（无 I/O 纯几何融合）与 [`approach_route.py`](../../dashboard/src/approach_route.py)（`dry_run_only: True`）负责语音-视觉-LiDAR 关联与只读诊断，不作为当前默认 `vendor_polar` 路径的二次否决门槛。

## 4. 声源转头与头部控制仲裁

系统中有三个会动头的模块，均在 Dashboard 内协调避免互相抢头：

- **[`HeadCommand`](../../dashboard/src/head_command.py)**：向 `/ControlHeadMotion_topic` 发布 `[yaw*10, pitch*10, 100, 100]`，强制限制 `yaw ∈ [-38°, 38°]`、`pitch ∈ [-33°, 38°]`，复用 `BASE_GATE_LOCK` 与急停保持原子互斥。
- **[`SoundGazeController`](../../dashboard/src/sound_gaze.py)**（10 Hz）：默认被动朝声源转头。支持**开放 DOA 模式**（消费 [`SoundLocalizationClient`](../../dashboard/src/sound_localization_client.py) 5 Hz 轮询 `:8095` 的结果，过滤身后 `|azimuth| > 90°`，两帧一致后经 EMA 平滑转头）和**指定说话人模式**（持久化 `target_speaker_id` 至 `data/sound_gaze.json`，监听 `ws://127.0.0.1:8093/ws/speakers/events` 的 `localized_candidate`）。
  - **让权规则**：当靠近处于 `starting / approaching / stopping`、厂家 FullPlan 或 HeadOnly 占用头部、手动动作含 `controls_head`、急停/摔倒、头姿过期（>0.5 s）或正在播报 TTS 时自动阻塞让权。
- **[`HeadTrackingController`](../../dashboard/src/head_tracking.py) 与 [`head_search.py`](../../dashboard/src/head_search.py)**：通过 [`HeadTrackingRosTransport`](../../dashboard/src/head_tracking_ros.py) 管理厂家 HeadOnly Action（`/start_to_control_head`，`task=0`）与暂停服务（`/audio_track/pause_head_control`），在播报或手动动头时自动暂停；在需要显式找人时提供 `search_once()`（当前视野观测 → 校准视觉居中 → 厂家 HeadOnly 搜索 → 必要时回落有界三点扫视 `BoundedHeadSweep`：`±38° / 0°`）。

## 5. 其他子系统与代码现状提示

- **音量保护（[`speaker_volume.py`](../../dashboard/src/speaker_volume.py)）**：封装 ALSA `duplexaudio` 的 `DAC` 感知音量控制，硬限制最大 60%（`-5.0 dB`）以防自激回声，超限返回 409 `echo_risk_volume_limit`。
- **TTS 与音频代理（[`tts_player.py`](../../dashboard/src/tts_player.py)、[`audio_monitor.py`](../../dashboard/src/audio_monitor.py)）**：纯代理 `:8091`，音频服务负责采集和播报。`AudioMonitor` 仅在浏览器有 PCM 查看者时才按需连 `:8091/ws/audio/input` 并只缓存最新 20 ms 帧。
- **表情代理**将 `GET/POST /api/expression` 转给机器人运行的视觉服务，由该服务负责表情仲裁并向 `/emoji/index` 发布索引。Dashboard 保留了租约式控制器实现，当前 HTTP 路由走视觉服务代理。[代理路由](../../dashboard/src/main.py) · [控制器](../../dashboard/src/expression_control.py)

## 6. 核心文件速查

| 关注点 | 文件 |
| --- | --- |
| 服务入口、仲裁与配置 | [`main.py`](../../dashboard/src/main.py)、[`config/dashboard.json`](../../dashboard/config/dashboard.json)、[`config/vendor_commands.json`](../../dashboard/config/vendor_commands.json) |
| ROS 状态与监控 | [`ros_collector.py`](../../dashboard/src/ros_collector.py)、[`state.py`](../../dashboard/src/state.py)、[`system_monitor.py`](../../dashboard/src/system_monitor.py)、[`audio_agent_status.py`](../../dashboard/src/audio_agent_status.py)、[`control_audit.py`](../../dashboard/src/control_audit.py) |
| 运动控制与序列 | [`vendor_control.py`](../../dashboard/src/vendor_control.py)、[`motion_control.py`](../../dashboard/src/motion_control.py)、[`motion_state.py`](../../dashboard/src/motion_state.py)、[`motion_sequence.py`](../../dashboard/src/motion_sequence.py) |
| 主动靠近与感知 | [`approach_person.py`](../../dashboard/src/approach_person.py)、[`approach_ros.py`](../../dashboard/src/approach_ros.py)、[`interaction_ros.py`](../../dashboard/src/interaction_ros.py)、[`approach_perception.py`](../../dashboard/src/approach_perception.py)、[`approach_head_follow.py`](../../dashboard/src/approach_head_follow.py)、[`person_fusion.py`](../../dashboard/src/person_fusion.py)、[`approach_route.py`](../../dashboard/src/approach_route.py) |
| 声源转头与头部控制 | [`sound_gaze.py`](../../dashboard/src/sound_gaze.py)、[`sound_localization_client.py`](../../dashboard/src/sound_localization_client.py)、[`head_command.py`](../../dashboard/src/head_command.py)、[`head_tracking.py`](../../dashboard/src/head_tracking.py)、[`head_tracking_ros.py`](../../dashboard/src/head_tracking_ros.py)、[`head_search.py`](../../dashboard/src/head_search.py) |
| 音视频与表情代理 | [`speaker_volume.py`](../../dashboard/src/speaker_volume.py)、[`tts_player.py`](../../dashboard/src/tts_player.py)、[`audio_monitor.py`](../../dashboard/src/audio_monitor.py)、[`vision_client.py`](../../dashboard/src/vision_client.py)、[`expression_control.py`](../../dashboard/src/expression_control.py) |
