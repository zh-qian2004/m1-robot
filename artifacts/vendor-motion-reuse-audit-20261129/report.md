# 厂家运动能力复用审计

日期：2026-11-29（Asia/Shanghai）  
机器人：`192.168.137.169`  
边界：只读检查 OpenAPI、运行进程、ROS Action/Topic/Parameter、厂家参数文件和历史日志；未发布消息、未发送 Action Goal、未切换生命周期、未改变参数、未控制头部或底盘。

## 二元结论

**有问题。** 前半球 V2 尚无端到端证据，但“必须自研脉冲式运动控制器”不是当前已证明的结论。厂家已经提供两套可复用的规划执行能力；应先完成适配验证，只有它们无法接收本项目目标时才回退自研。

## 能力清单

### 1. 厂家 FullPlan：当前第一候选

运行中的 `/app/joyin/bin/audio_track/.../audio_track_main` 暴露 `/start_to_audio_track`，以 `odom_combined` 为局部坐标，不依赖 SLAM 地图。运行参数和日志表明它已经包含：

- 人员极坐标目标消费、目标丢失确认和目标位置死区；
- 局部路径生成、Pure Pursuit 跟踪、速度/加速度约束；
- LiDAR/融合点云障碍检查、车体包络、近障降速和制动距离限速；
- 距离保持、到达停住、丢失点恢复、旋转搜索和正脸找正状态；
- `/cmd_vel` 输出及轮式里程/IMU 融合。

关键运行值包括：`follow_distance=0.8 m`、`follow_min/max_radius=0.4/1.0 m`、目标丢失确认 `0.6 s`、线速度上限 `0.30 m/s`、跟随障碍余量 `0.25 m`。这些值证明功能已经实现，不等同于本项目验收通过。

FullPlan 的已知缺口不在规划器，而在目标入口：它消费 `/audio_track/polar_target`；当前唯一发布者是厂家 `/vision`。OpenAPI 的 Follow `ID` 明确只是占位，ROS Action 也没有 target id/ROI 字段。2026-11-28 的单次只读审计中，人物贴近画面边缘时厂家目标连续 `target_lost`。因此应先通过声源引导转头把唯一人物置于有效视野，再核对厂家极坐标与仓库锁定人物的方位/距离是否一致，然后才启动 FullPlan。

当前阶段允许单人、静止、空旷实验室，因此不需要先解决通用多人 ID 注入：启动前和运行中做几何一致性监测即可满足第一版目标关联范围。若转头居中后仍不能稳定得到厂家极坐标，才判定该路线失败。

### 2. 厂家 Navigation：第二候选

运行中的 `joyin_navigation` 暴露 `/start_to_navigation`，Action `navigation_mode=1` 接受 `map` 坐标系的 `PoseStamped` 两点导航目标。其 Nav2 派生栈已包含：

- Theta* 全局规划、Savitzky-Golay 路径平滑；
- 20 Hz Dynamic Window Pure Pursuit 控制器；
- 全局/局部 costmap、障碍代价降速、进度/卡住/打滑检查；
- 原地转向、最大 `0.35 m/s` 线速度、最大 `0.6 rad/s` 角速度。

仓库已有 `ApproachRosTransport` Action 适配器，能够发送 `map` 目标并接收反馈/结果，所以无需重新写导航客户端。

当前它还不能直接使用：实机 `navigator_wrapper` 和 `controller_server` 均为 `inactive`，`/map` 没有发布者，Dashboard 也没有 `map→base_link` 位姿。若 FullPlan 失败，可复用厂家建图/定位流程，把静止呼叫者 `(x,y)` 转成地图目标，并在用户前 `0.8 m` 生成停靠点；这仍比自研路径规划和底盘控制更合适。

### 3. 基础 `motion.control`：只作诊断与兜底

OpenAPI 提供 `move/strafe/stop/emergency_stop`，本机也已有 Dashboard 白名单、有限时长、自动停止和审计。它是执行原语，不是目标规划器。只有 FullPlan 和 Navigation 都被明确证伪时，才用它实现最小脉冲闭环。

## 路线决策

运动层按以下优先级推进：

1. **FullPlan 适配**：仓库负责呼叫事件、声源引导和启动前目标一致性；厂家负责局部规划、避障、接近和停止。
2. **Navigation 适配**：若 FullPlan 目标入口不可用，启用厂家地图导航；仓库只负责把静止呼叫者相对位置转换为地图停靠点。
3. **自研脉冲控制**：仅在两套厂家执行后端都不能接受目标时启用，不再作为默认主线。

## 新增工具

`dashboard/scripts/audit-vendor-motion-stack.py` 是可复用的只读审计脚本。它读取 Action 可用性、生命周期、topic 发布/订阅关系和关键运行参数；不会发布消息、发送目标或改变参数。本轮实机结果：

- `/start_to_audio_track=true`；
- `/start_to_navigation=true`；
- `/audio_track/polar_target` 唯一发布者为 `/vision`；
- `audio_track_node` 135 个参数中读取到完整跟随/局部规划关键参数；
- `controller_server` 读取到实际加载的 DWPP 参数；
- Navigation 生命周期 inactive，`/map` 无发布者。

脚本已同步到机器人 `/userdata/developer/dashboard/scripts/audit-vendor-motion-stack.py`，无需重启服务；本地与远端 SHA-256 均为 `60b4a5878c567dc1d817ca48075b60a1e074822477a1bbcdd2c07d1a6fdcd000`。

## 下一步判定门

1. 复用已有数据和只读在线观测，完成“声源方向 → 头部转向 → 唯一人物居中 → 厂家 polar 有效且与仓库人物一致”。
2. 通过后在单人空旷场景执行一次受限 FullPlan 靠近，检查前左/正前/前右的路径、停止与目标持续一致性。
3. 只有步骤 1 或 2 失败且有明确证据时，才进入 Navigation 地图路线；只有 Navigation 也被明确证伪时才开发自研脉冲控制器。

