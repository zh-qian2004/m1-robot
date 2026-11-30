# M1 前半球呼叫者主动靠近：现场 TODO

更新于：2026-11-30（Asia/Shanghai）

本文件只列需要用户物理参与的事项。软件实现、远程服务、诊断、采样控制、分析和部署由 Agent 负责；已完成的旧采样记录见 [`FIELD_TODO_HISTORY_20261128.md`](FIELD_TODO_HISTORY_20261128.md)。

## READY

无线连接、Dashboard和语音Agent均已恢复；工具立即受理、后台绑定与搜索版本已部署。13:44实测发现并
修复“已看到唯一人物，但播放状态IPC把该帧推过800 ms时效门”的串行竞态。Dashboard重启后尚未收到
新的厂家装车/充电业务事件；运动复测前需要用户把机器人移出充电桩、保持装在轮式底座上；然后由一名呼叫者
在前左约35°、1.5–2.5米处面向机器人自然说“你好M1”，待机器人回应后说“到我这边来”。
不需要运行采集脚本、补录音或播放测试音；Agent从已有日志验收。

## WAITING_AGENT

### FIELD-V2-01G 前左真实接近复测

停止合同、有限补扫、视觉快速路径和校准视觉居中均已部署。厂家HeadOnly停止后俯仰复位的适配已修复；
大角度水平转头导致detector重编号时，只允许一次方向一致迁移，纯俯仰恢复换人会拒绝。
上一轮已证明入口会创建Dashboard任务并完成左转居中，但tracker在准备阶段再次换号。稳定同人重编号门
现已部署；下一次自然呼叫用于确认人物—LiDAR—polar预锁和FullPlan真实启动，不重复采集数据。
同轮日志证明厂家有效polar不强制要求`has_face=true`；其启动阶段需要先选出唯一body/head。控制器现会在
既有8秒静止窗口内等待有效polar，不再因首批无效帧立即关闭生产器。呼叫者仍面向机器人，以保持厂家的
最佳检测条件。02:31/02:33复测另暴露模型工具调用早于本地讲话证据汇合的竞态；现保留3秒延迟复核，
并合并同turn重复请求。工具现在立即回复正在寻找，讲话绑定和HeadOnly在后台继续；下一轮日志可分别报告
前台受理、后台状态、原因及是否已启动，不再让Agent交互线程同步等待整个搜索链。
13:44最新两轮已证明当前画面能确认唯一人物；失败是方位计算前的重复播放IPC消耗了人物帧时效。现先计算
方位、再复核播放状态，并在静音确认后刷新同姿态人物帧；模拟500 ms IPC回归与全量测试均通过并已部署。

### FIELD-V2-02 厂家 FullPlan 三方向受限靠近验证

目的：确认厂家局部规划器能从正前、前右继续接近同一名静止人物并停住，且运行中厂家极坐标持续对应仓库锁定人物。依赖 FIELD-V2-01E 通过；转为 READY 时会一次给出两个站位与成功条件，不额外采集音频。

### FIELD-V2-03 五点端到端验收

目的：在约 `+75°/+35°/0°/-35°/-75°` 五个前半球代表点各完成一次呼叫、搜索、接近和当前0.3米目标的到达停止。依赖前两项通过以及Agent工具已切换到V2；转为READY时会一次写清全部站位、呼叫内容、成功标准和重试规则。

## COMPLETED

### FIELD-V2-01F 前左真实接近复测（定位到准备阶段track再次重编号）

已完成：本轮模型调用`m1_approach_caller`并创建operation。头部从约`0.3°`转到左侧`32.9°`，
同一tracking epoch内唯一人物从track `1226`迁移到`1233`；polar准备期间tracker再次换号，旧预锁以
`head_search_target_changed`停止。FullPlan未启动、行程为0。现已部署稳定重编号门：同epoch、连续
至少3帧/150 ms、唯一confirmed person、头姿稳定且机身方位误差≤5°才迁移；真正换人仍拒绝。
证据见[`artifacts/v2-prelock-track-churn-20261130/report.md`](artifacts/v2-prelock-track-churn-20261130/report.md)。

### FIELD-V2-01E 前左真实接近验收（定位到模型未调用工具）

已完成：01:15唤醒成功，三轮讲话均进入实时模型，其中两轮准确转写为“到我这边来”；模型三次都只
生成语音回复，`hasFunctionCall=false`，没有`m1_approach_caller`调用。Dashboard和FullPlan从未收到
任务，底盘未启动，因此本轮失败与声源、视觉、LiDAR或厂家规划器无关。现已部署同turn确定性后备触发，
模型正常调用时去重，模型漏调时仍按原讲话证据进入同一厂家链；本轮无需补采音频。

### FIELD-V2-00 恢复场地条件

21:42再次在线确认机器人移出充电桩、已在轮式底座上，双轮停止。此前重启后的充电/未装车阻塞已解除。本轮无需播放测试音或执行采集脚本。

### FIELD-V2-01C 前左端到端第三次验证（定位到异步传感器配对与唤醒延迟）

已完成：本轮讲话和 HeadOnly 搜索均完成，但 FullPlan 仍未启动。operation
`a4ffa5ca41c84716893b38db7f2a3146` 先遇到一次 `lidar_stale`，随后因
`sensor_time_mismatch` 结束；根因是旧预锁把同一 HTTP 轮询记录误当作同一采集时刻，同时每次复制
约 30 秒 LiDAR 历史，单次预锁耗时数秒。日志还显示本地 KWS 已快速命中，但首次 Realtime 冷连约
`830 ms`，唤醒词又作为用户语音送给模型，约 5 秒后播出的问候与后续命令重叠。现已改为按真实时间戳
跨轮询配对、只复制最近感知窗口，并对 `sensor_time_mismatch/range_history_unavailable` 做 8 秒内静止
重试；待机时预热 Realtime，检测前的唤醒词音频只留在本地，检测后的命令帧仍完整缓存。无需补采音频。

### FIELD-V2-01B 前左端到端第二次验证（定位到瞬时 LiDAR 与反馈链问题）

已完成：本轮讲话再次正确绑定，厂家 HeadOnly 返回 feedback `5`、确认看到人并正常停止；随后唯一
人物/LiDAR/polar 预锁在一次瞬时 `lidar_stale` 上直接终止，FullPlan 没有启动，双轮始终为 0。
同时发布包主入口没有把 lifecycle 事件发布器传给观察器，因此 Agent 没有主动报告后台失败。控制器
现已对 `lidar_stale/scan_unavailable` 增加最多 8 秒的有界静止重试，超时仍失败关闭；Agent 主入口
也已接通后台状态事件并加入发布校验。本次失败不需要补采音频。

### FIELD-V2-01A 前左端到端首次验证（定位到入口问题）

已完成：本轮讲话成功绑定到用户指令，厂家 HeadOnly 返回 feedback `5`、确认看到人并正常停止；
底盘没有移动，FullPlan 没有启动。日志定位到两个独立软件问题：Gateway 在 5 秒提前返回
`client_action_timeout`，Dashboard 随后又因短指令窗内有效自研 DOA 少于两帧，以
`utterance_sound_measurements_insufficient` 拒绝预锁。两处均已修复并发布；本次失败不需要补采音频。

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

