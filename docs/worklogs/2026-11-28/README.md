# 2026-11-28 工作日志

时间范围：2026-11-28（Asia/Shanghai）  
项目 Target：**用户叫一声机器人，机器人能主动靠近用户。**

## 日终结论

**有问题。** 尚无一条独立记录证明“真实呼叫 → 唯一呼叫事件 → 正确呼叫者 → 可规划位置 → 安全运动 → 到达停止”完整成功。今天解决了观测时序、静态空间关联、控制准备竞态和无运动路线审计，但真实运动安全门仍未通过。

## 今天完成的工作

### 1. 把工程主线重新对齐到端到端 Target

- 明确声音方向只是呼叫者关联线索，不直接驱动运动。
- 将 TODO 按“呼叫事件 → 正确呼叫者关联 → 可规划位置 → 安全运动 → 到达停止”重排。
- 将用户现场工作独立维护在 `FIELD_TODO.md`；日终没有 READY 的用户任务。

### 2. 恢复无线连接和 Dashboard

- 使用机器人地址 `192.168.137.169`，确认不依赖数据 USB。
- 修复 Dashboard 启动检查，避免旧孤儿进程冒充新实例健康。
- 本轮最终实机 Dashboard 进程 PID 为 `9065`；音频、视觉和 LiDAR 观测在线，控制器保持 `idle`、双轮速度为 0。

### 3. 纠正视觉延迟结论并恢复 LiDAR

- 证伪“视觉固定延迟约 3.5 秒”：旧实现错误地把两个不同序列号按数值相等绑定。
- 改为只采用厂家日志能够证明的精确映射；最近 100 个精确锚点的采集到检测结果延迟为 `79.0–206.4 ms`，中位数 `92.6 ms`。
- 将检测订阅改为 best-effort 最新状态，避免服务重连后回放积压结果。
- 通过 `/lidar_enable` 恢复 2D LiDAR，最新实机扫描持续更新；本轮路线审计时序号为 `624`、年龄约 `366 ms`。

### 4. 复用已有数据完成静态几何关联

- 复用既有视觉/LiDAR 联合数据，不重复六段采样。
- 根据用户确认的“机器人左前方”修正符号解释；两段人物—LiDAR证据的最大方位差为 `0.20°`、`0.91°`，唯一簇比例为 `6/7`、`7/8`。
- 生成并部署候选 `approach-calibration.json`，但显式保留 `deployable=false`、`motion_allowed=false`，未把开发证据伪装为可运动标定。

### 5. 完成外部手机双路音频时序分析

- 会话：`artifacts/audio-pipeline-timing-sessions/20261128T144115.608153Z`。
- 三轮偏移为 `303.4 / 271.4 / 297.3 ms`，无丢帧、无连续性中断；两轮通过冻结质量门，第三轮四通道峰位置一致但峰强度略低。
- 得到开发用相对修正：处理后讲话流相对原始阵列约晚 `297.3 ms`，保守界 `±50 ms`。
- 该结果只证明两个音频链路的相对对齐，不证明音频—视觉/LiDAR 的绝对对时，也没有写入可激活 profile。
- 新增聚合分析脚本并接入可复用采集框架，完成三轮后可自动汇总。

### 6. 修复原生目标准备竞态并审计厂家 FullPlan

- 修复 `dashboard/src/interaction_ros.py` 的准备竞态：启用/停止后不再留下错误的 pending 状态。
- 实机只读审计中，仓库视觉在 12/12 个快照中稳定看到同一人员轨迹；厂家目标却在 12/12 个快照中均报告 `target_lost`，距离和头部缓存为无效值。
- 全程未启动 FullPlan，轮速保持 0。证据表明厂家原生目标当前不能直接等同于本次呼叫者。

### 7. 实现自有几何路线的无运动替代审计

- 新增 `dashboard/src/approach_route.py` 和 `GET /api/approach/route-audit`。
- 审计要求显式验证运动轴、车体包络、行程观测、障碍余量、独立停止、呼叫者目标、装车/充电状态和同一扫描路线走廊。
- 只在所有门通过时生成“先横移、后前进”的 dry-run 阶段；接口永远不下发命令，`movement_authorized` 永远为 `false`。
- 实机返回 `dry_run_ready=false`，准确列出尚未验证的安全门，并保持机器人静止。

### 8. 将路线审计强绑定到本次呼叫

- 修复路线审计可读取“最近一次关联快照”但未证明属于本次呼叫的安全缺口。
- 新增 `POST /api/approach/route-audit`：对请求中的 `utterance` 重新关联，并要求 `call_event_id`、讲话绑定和目标锁一致。
- 原 GET 仅保留诊断用途，固定要求显式呼叫事件，不能成为 ready 路线。
- 完整 Dashboard 回归更新为 `341 passed, 8 skipped, 31 subtests passed in 22.16s`。
- 23:57 部署至机器人，远端 SHA-256：`main.py=ae6cb3f5...a5130b77`、`approach_route.py=95391cc5...f0c6e736`；备份位于 `/userdata/developer/dashboard/backups/20261128T235704-call-bound-route/`。
- 新 Dashboard PID `31110`。GET 和不完整 POST 实机 smoke 均失败关闭，控制器 `idle`、双轮速度为 0。

## 代码、部署与测试

- 新增几何路线审计测试 6 项。
- Dashboard 完整回归：`338 passed, 8 skipped, 31 subtests passed in 24.06s`。
- 外部音频时序采集/聚合定向回归：`9 passed`。
- `interaction_ros.py` 实机部署 SHA-256：`29fda0409db4b94b96d529791914d57925245bd8f14430c8dc0582753ad92752`。
- `main.py` 实机部署 SHA-256：`3f382c34ad6c12b6720f7f5d0ff3968ac2adc054594631e8c0f9b338ff3ebbcf`。
- `approach_route.py` 实机部署 SHA-256：`3bcb0ff0c62259be30935a3d42fa758ae85bd4e423facf75a7e79383586f648e`。
- `build-static-approach-profile.py` 实机部署 SHA-256：`0f12b1352a71a78a6dc5d726bd438219e68b243bb610cbd035bde205be6a8281`。
- 机器人备份：`/userdata/developer/dashboard/backups/20261128T2255-preparation-race/` 与 `/userdata/developer/dashboard/backups/20261128T2335-geometric-route/`。

## 日终阻塞

路线审计当前阻塞于：几何运动路线未验证、命令轴未验证、车体包络未验证、行程观测未验证、障碍余量未验证、独立停止未验证、呼叫者几何目标不可用、未确认装车、充电/充电桩状态未确认、路线走廊净空不可用。

这些是安全运动的必要条件，不是要求用户立即处理的现场事项。Agent 下一步先继续补软件与只读证据；只有进入低速短距离运动验收前，才会把明确的一次性现场步骤移入 `FIELD_TODO.md` 的 READY。

## 下一步

1. 将唯一呼叫事件和视觉人员绑定为带年龄、方位与不确定度的几何目标。
2. 验证机器人坐标系下的运动命令轴、车体包络、路线走廊和可独立确认的停止反馈。
3. 通过无运动 dry-run 后，冻结低速/短距离/停止规则并进行受限运动验收。
4. 最后执行独立端到端验收，按成功率、错人、拒动和停止安全性给出结论。

## 主要证据

- [几何路线只读审计](../../architecture/geometric-route-audit.md)
- [工程 TODO](../../../TODO.md)
- [现场 TODO](../../../FIELD_TODO.md)
- `artifacts/native-target-readonly-audit-20261128T2250Z/report.md`
- `artifacts/horizontal-bearing-profile-20261128/report.md`

