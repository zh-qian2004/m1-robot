# M1 主动靠近用户：现场 TODO

更新于：2026-11-29 02:12（Asia/Shanghai）

本文件只列需要用户物理参与的事项。软件实现、远程服务、诊断、采样控制、分析和部署由 Agent 负责；已完成的旧采样记录见 [`FIELD_TODO_HISTORY_20261128.md`](FIELD_TODO_HISTORY_20261128.md)。

## READY

当前没有阻塞实验室 MVP 的用户现场 TODO。

## WAITING_AGENT

### FIELD-E2E-01A 复用已有几何与声学证据

六段联合采集已取消。旧静态点位已足以拟合视觉水平角，并在两个未参与拟合的留出点上得到约 `0.05°`、`1.36°` 误差；已有四方向手机录音可继续作为粗声源开发证据。旧联合会话的 LiDAR 六段均错误引用同一过期扫描，不能复用。

Agent 已生成可重建的水平人物方位组件，并完成当前新鲜 LiDAR 的只读 dry-run。12 次实时快照中 LiDAR 序号持续增长、头部姿态在组件适用范围内，但画面没有人物，因此无法完成距离关联。现场工作已缩小为 READY 中的两段无音频验证，不会重复六段手机/音频采集。证据见 [`artifacts/horizontal-bearing-profile-20261128/report.md`](artifacts/horizontal-bearing-profile-20261128/report.md) 与同目录 `live-readonly-audit.json`。

### FIELD-E2E-02 静态呼叫者关联验收

目的：在机器人不移动的情况下，验证一次呼叫能否绑定到正确的视觉人员和距离观测。

依赖：统一 `call_event_id`、新鲜 LiDAR/位姿、标定采样方案和静态 dry-run 已准备好。转为 READY 时会一次写清站位、呼叫内容、重复次数、每次时长和失败重录规则；不会先让用户摆位再解释录什么。

### FIELD-E2E-03 受限轮式运动与停止验收

目的：在低速、短距离条件下验证开始、取消、目标丢失停止、急停和到达停止。

依赖：无运动 dry-run 已通过、最终 profile 已部署、机器人装车且未充电。转为 READY 前必须冻结速度/行程、清空路径、明确硬件急停位置，并要求现场人员持续看护。

### FIELD-E2E-04 独立端到端验收

目的：验证“用户叫一声机器人，机器人主动靠近正确用户”。

依赖：前述静态关联、导航观测、标定和受限运动全部通过。正式试验前由 Agent 冻结场景、次数、成功/失败定义和记录方式；用户只负责自然呼叫和现场安全看护。

## 后续产品化基线（不阻塞当前 MVP）

- 当前 MVP 仅保留“离开充电桩”和“有限时长后自动停止”两项执行条件。
- 感知过期、目标歧义、profile、避障和精确停止列为后续产品化增强，不阻塞 FIELD-MVP-01。
- 用户未收到本文件中的 READY 指令时，不需要自行启动脚本、恢复服务或尝试底盘动作。

## COMPLETED

### FIELD-MVP-01 完成一次“过来”实机演示

已完成：2026-11-29 02:08:48 用户唤醒机器人，02:09:15 Agent 调用 `m1_approach_caller`，02:09:17 Dashboard 下发 1.5 秒 `MOVE_FORWARD`，02:09:19 自动停止；用户确认机器人确实靠近。随后用户要求“回去”，02:09:33 触发独立 `MOVE_BACKWARD` 并于 02:09:35 自动停止。最终 `is_on_car=1`、未充电、机器人停止。Dashboard 尚未从厂家轮速遥测确认位移，作为后续可观测性增强记录，不阻塞本阶段完成结论。

### FIELD-E2E-AUDIO-01 外部独立声源时序重复性

已完成：会话 `20261128T144115.608153Z` 保存了三轮各 12 秒的六通道原始 WAV、处理后单声道 WAV、完整 manifest、哈希和分轮分析。三轮均无断流和丢帧；处理后内容相对原始阵列的偏差为 `303.4/271.4/297.3 ms`。冻结分轮质量门通过 `2/3`：第三轮四个有效通道峰位置仍一致，但 robust-z `7.01–7.59` 低于预设 `8.0`，没有事后改判。跨轮分析给出开发用相对校正 `297.3 ms ±50 ms`；由于手机播放没有独立物理起音时间戳，它不验证绝对音频采集延迟、不激活 profile、不授权运动。当前不要求用户重采。证据见 [`artifacts/audio-pipeline-timing-sessions/20261128T144115.608153Z/report.md`](artifacts/audio-pipeline-timing-sessions/20261128T144115.608153Z/report.md)。

### FIELD-NET-03 恢复机器人无线连接

已完成：机器人 `192.168.137.169` 恢复 SSH，Dashboard 已重新部署并通过无线隧道转发到 `http://127.0.0.1:8080`。当前 Dashboard PID `2127`；控制器 `idle`、左右轮速均为 0、没有活动运动命令。Agent 已再次调用 `/lidar_enable`，扫描恢复为新鲜数据。重启后的业务参数当前报告 `is_on_car=0`、`is_charging=1`，因此所有运动路径继续失败关闭；在后续确实需要运动验收前不要求用户处理该物理状态。本轮没有发送头部或底盘命令。

### FIELD-E2E-01 两段无音频人物—LiDAR 验证

已完成：会话 `20261128T114816.662247Z` 包含正前方 7 帧、左前方留出 8 帧，每帧均只有一个确认人物，无录音、头部或底盘动作。用户确认第二段人物位于机器人自身左前方，修正视觉/LiDAR 横向符号后，两段人物框与 LiDAR 簇最大方位差分别为 `0.20°`、`0.91°`；唯一簇比例为 `6/7`、`7/8`，静态距离 MAD 约 `0.001 m`、`0.002 m`。静态范围关联组件通过，不要求重采。证据见 [`artifacts/lidar-person-analysis-20261128T114816Z/robot-left-corrected/report.md`](artifacts/lidar-person-analysis-20261128T114816Z/robot-left-corrected/report.md)。

### FIELD-E2E-00 移出充电桩并安装到轮式底座

已完成：机器人报告 `is_on_car=1`、`is_on_charger=0`、`is_charging=false`，控制器空闲且左右轮速为 0。Agent 调用厂家 `/lidar_enable`，日志返回 `success=True, message='Lidar enabled successfully'`；扫描序号持续增长，接收新鲜度约 0.1–0.3 秒、约 439–442 个有效点。调用进程已自行退出，陈旧 PID 文件已清理，未调用 `/lidar_disable`。没有发送底盘、头部或录音命令。

### FIELD-NET-02 重启机器人清理控制面挂起

已完成：硬件重启后 SSH 恢复；Audio Service、Vision Service 和 Dashboard 在线。Agent 已部署业务消息防御性解析修复，本地/远端 SHA-256 均为 `1ca66206f1345dbb217c0cc519feb4054a4865a467fcfd15588a44f26c9bd490`，Dashboard 新 PID 为 `6709`，`approach_ros_error=null`。本机 Dashboard 转发已恢复到 `http://127.0.0.1:8080`。没有发送底盘、头部或录音命令。

### FIELD-NET-01 建立机器人无线维护链路

已完成：Windows 经 `Microsoft Wi-Fi Direct Virtual Adapter #2` 到达机器人 `192.168.137.169` 的 SSH 通道，不依赖 USB。Agent 已完成视觉诊断、部署、LiDAR 恢复和只读状态核验；过程没有录音、头部动作或底盘动作。

