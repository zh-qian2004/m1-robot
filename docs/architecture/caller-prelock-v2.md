# 前半球呼叫者主动靠近 V2

**实机验收有问题。** 前左、正前、前右三个位置都需要独立记录从呼叫到停稳的全过程。配置的停止目标为 **0.50 米**，实际停车距离待测。

当前范围是平整空旷的实验室、轮式底座和一名静止呼叫者。呼叫者位于机身前半球，约定 `base_link` 的 `x` 向前、`y` 向机器人左侧。单人场景使用厂家选中的人物，尚无多人身份消歧的证据。

## 现行链路

1. **接收指令。** 前台工具 `m1_approach_caller`、用户转写和本地 ASR 都可触发靠近。同一对话轮次的请求合并为一个任务。前台工具使用当前有效轮次，无需等待句末声纹结果。Agent 向 Dashboard 提交 `POST /api/approach/start`，用 `operation_id` 查询进度。见 [Agent 工具](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)和 [Dashboard 路由](../../dashboard/src/main.py)。
2. **选择目标入口。** 默认 Agent 调用使用 `selection_mode=current_view`，Dashboard 在这一入口跳过显式 HeadOnly 搜索。声源自动转头提供平时的朝向引导。其他需要搜索的入口保留厂家 HeadOnly，人体框和短时轨迹可用于搜索及诊断。底盘运动前由 Dashboard 检查控制权、装车和充电状态。
3. **等待厂家目标。** Dashboard 准备厂家视觉目标，默认 `perception_mode` 为 `vendor_polar`。控制器等待当前 operation 创建后收到的有效 `/audio_track/polar_target`，要求数据年龄不超过 1 秒、距离大于零。该目标来自厂家视觉，单人开发范围内没有独立的身份核验。见 [厂家会话](../../dashboard/src/interaction_ros.py)和 [控制器](../../dashboard/src/approach_person.py)。
4. **准备规划感知并交给 FullPlan。** Dashboard 并行请求 `/audio_track/follow_polar_control` 和 `/inform_perception`，等待本轮请求后产生的新 `/tof_selected` 点云，再启动厂家 ROS 2 Action `/start_to_audio_track`。若规划点云没有就绪，本轮返回可重试的感知失败，不启动只能持续输出零速度的 FullPlan。厂家负责人物跟踪、测距、规划、避障和到达判断。固定点 Navigation 是显式后备路径。
5. **确认停止。** Dashboard 独立监督超时、行程、取消、目标丢失和车辆状态。厂家到达反馈触发停止收尾，终态还需车轮停稳证据。FullPlan 启动时厂家视觉可能短暂重启，代码仅在启动初期且双轮仍为零的条件下容许短暂目标缺口。

本地视觉、头姿与 2D LiDAR 联合测距用于[只读诊断](geometric-route-audit.md)。当前默认运动路径以厂家 polar 为目标，几何预锁不作为启动或运行中的二次门槛。底盘状态和独立停止检查仍由 Dashboard 执行。

## 按需采集本地感知记录

默认配置下，Dashboard 启动、预检、声源转头和当前视野靠近均不启动本地感知历史线程。显式搜索才加载搜索策略。预检中 `perception_idle` 仅表示本地诊断空闲，厂家运动状态由 `controller` 和 `native_session` 报告。

只读查询 `GET /api/approach/diagnostics/observations` 返回现有记录。需要采集时加上 `?sample=true`，首次请求可能返回空列表。持续采集时每秒请求一次。所有读者共用一个线程，最后一次续期约 3 秒后停止轮询并清空历史。该接口不启动厂家动作或底盘运动。

要按讲话时间查询人物和雷达记录，请在说话前开始采集，并持续到查询结束。空闲期间没有可回溯的联合记录。标定接口可直接获取当前帧。`POST /api/approach/prelock` 会启动头部搜索，但不驱动底盘。

## 当前配置与验收

[Dashboard 配置](../../dashboard/config/dashboard.json)的停止目标为 **0.50 米**，目标带为 0.45–0.55 米。部署时需分别核对厂家跟随点、StopHold 和 Dashboard。修改 Dashboard 配置不会自动改写厂家参数。

| 用途 | 入口 |
| --- | --- |
| 查看任务进展和停止结果 | `GET /api/approach/status`，用 `operation_id` 找回同一任务 |
| 查看感知观测记录 | `GET /api/approach/diagnostics/observations` |
| 运行模拟到达、缺失目标和丢失目标回放 | [离线构建与回放](../development.md#无机器人开发环境) |
| 实机验收 | [现场 TODO](../../FIELD_TODO.md)，分别记录本轮呼叫、厂家目标和 FullPlan 反馈、车轮速度及物理停止距离 |

离线回放验证软件接线和状态转换。配置回读确认参数，物理停止距离以独立实机量测为准。
