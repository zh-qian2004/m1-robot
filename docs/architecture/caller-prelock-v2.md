# 前半球呼叫者预锁 V2

更新：2026-11-29

## 目的

在不启动底盘的前提下，把本轮“过来”讲话绑定到前半球粗方向，并在厂家唤醒转头后，
用视觉人员、实时头姿和 2D LiDAR 形成 `base_link` 下的单人候选；随后核对厂家
`/audio_track/polar_target`。只有预锁一致，后续 FullPlan 才有资格启动。

## 厂家能力复用

厂家 `business_atomic_action_plugin` 已实现 `audioLocationHeadControlTree`。日志证据显示
`AudioLocationHeadControl` 读取 `audio_angle`，转成有符号角度，限制到 ±38°，检查机器人未
跌倒后发布头部动作。该动作由唤醒链自动触发，因此仓库不直接发布低层头部电机话题。

相机约半视野与 ±38° 头部偏航组合，理论上能覆盖约 ±84° 的前半球区域；最边缘和未检出时
仍需后续有限补扫状态机。

## 数据链

1. `POST /api/approach/direction` 从本轮 utterance 的确定时间窗内选取至少两次一致声源观测，
   生成稳定 `call_event_id`、`utterance_id`、方位和扇区；背后目标明确拒绝。
2. 厂家唤醒链完成转头；仓库不重复下发头部命令。
3. `POST /api/approach/prelock` 短暂启用 `/audio_track/follow_polar_control`，等待新帧，再只选择
   声源窗之后的视觉/头姿/LiDAR 记录。
4. 经验相机水平角先得到相机相对方位，再叠加稳定的实时头部 yaw 差，转换到
   `base_link`（`x` 前、`y` 左、左正右负）。
5. 在该方位角域中选择唯一 LiDAR 前景簇，输出 `(x,y)`、距离、不确定度和 person track 锁。
6. 厂家 polar 与仓库几何目标未同时一致前，`motion_ready=false`，不会启动 FullPlan。

## 开发门与停止边界

第一版实验室 V2 允许单人、静止、空旷环境。`development_perception` 可用 80 ms 有界
receipt-time 代替尚未独立标定的产品级采集延迟，但不会跳过以下条件：本轮讲话绑定、前半球、
新鲜帧、头姿在融合窗内稳定、唯一兼容人员、LiDAR 前景形状、厂家目标一致性。

`/api/approach/direction` 与 `/api/approach/prelock` 均声明
`movement_requested=false`、`movement_started=false`。prelock 只管理 polar 生产者的本地所有权；
结束时释放自己启用的生产者，不停止外部已有生产者。

## FullPlan 开发适配

`/api/approach/start` 现已复用同一预锁链作为 FullPlan 启动门。实验室开发配置只在单人、静止、
前半球范围启用厂家 polar 的 degree/metre 映射；严格 `approach-calibration.json` 仍保持
`native_target_mapping.verified=false` 和 `motion_allowed=false`。预锁必须同时获得唯一人员、
LiDAR 距离、稳定头姿和厂家 polar 几何一致性，否则任务在调用厂家 FullPlan 前结束。

通过启动门后，控制器复用 `/start_to_audio_track`，不自研局部规划或底盘轨迹。运行中继续用原
track/epoch 锁核对仓库目标与厂家 polar，监测 Action、车辆反馈、时长和行程；失配、丢失、取消
或异常会调用原生 stop，并独立补发 `MOTION_STOP`。`starting/approaching/stopping/arrived` 分开
报告，厂家 ACK 和 feedback 都不会单独被当作“已经到达”。

厂家参数中的 `0.30 m/s` 只作为开发阶段 `vendor_config_time_upper_bound`，状态明确保留
`travel_limit_fallback_verified=false`。部署时机器人在充电且未装车，start 冒烟被物理状态门
拦截，FullPlan 未启动、轮速保持 `0/0`。

## Agent 工具边界

端侧 `m1_approach_caller` 只接受与当前 tool-call 精确匹配的 turn 上下文，再从 speaker/utterance
服务取得该轮讲话时间窗。上下文缺失、讲话尚未就绪或调用期间被新轮次覆盖时直接返回
`needs_target`，不会退回旧的固定向前动作。Dashboard 的完整 prelock 响应在工具层压缩为
`call_event_id`、方向证据、目标位置、锁定门和失败原因，避免厂家准备细节或大对象占满实时工具结果。

发布 `edge-20261129-045830-fa27703-fc435986` 已完成这一切换；部署冒烟只验证无上下文的
fail-closed 路径，机器人保持 `idle`、轮速 `0/0`。该版本尚不启动 FullPlan，因此它完成的是
V2 的呼叫绑定与预锁入口，不是主动靠近 Target。

## LiDAR 自恢复

Approach ROS transport 为 `/lidar_enable`（`std_srvs/srv/Trigger`）维护无重叠、带超时的恢复器。
scan 超过 0.8 秒未更新时触发，失败后至少等待 5 秒再试；scan 恢复即停止请求。2026-11-29
实机验证从无 scan 恢复到约 447 个有效点且序列持续增长。

## 当前剩余

- 前半球边缘的有限补扫和结束后的中位姿态恢复；
- 前左、正前、前右三点的头部 yaw 符号、几何位置和厂家 polar 一致性实测；
- FullPlan 后端已接入 Dashboard；待三方向预锁实测通过后再接入 Agent 工具，并验证三方向接近与到达停止。
