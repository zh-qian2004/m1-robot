# 2026-11-29 工作日志

项目 Target：**用户叫一声机器人，机器人能主动靠近用户。**

## 当前结论

**有问题。** 尚无独立端到端成功证据，真实运动仍未授权。

## 已完成

### 厂家运动包络与障碍余量只读审计

- 确认运行中的 `audio_track_main` 明确加载厂家 FullPlan 参数文件；候选车体尺寸为 `0.32 × 0.24 m`，跟随障碍余量为 `0.25 m`。
- 确认运行中的 `joyin_navigation` 加载 costmap 参数文件；全局机器人半径为 `0.21 m`，局部半径为 `0.18 m`。
- 两套配置语义不同，未将任一配置值提升为实物外廓真值。
- 将候选值、配置路径、SHA-256 和运行进程加载证据写入静态 profile 生成器，同时保持 `verified=false`。
- 相关 profile 生成器与路线审计定向回归：`10 passed`。
- 全程只读，未发送 ROS、头部或底盘命令。

证据：[几何运动配置只读审计](../../../artifacts/geometric-motion-config-audit-20261129/report.md)

### LiDAR 无效射线语义保真

- 修复 ROS 适配层把 `+∞`、NaN 和越界值全部压成同一种 `None` 的信息丢失。
- 新快照分别输出有限命中、正无穷和未知射线的计数与索引；正无穷的空闲语义仍标为未验证。
- 部署 SHA-256：`approach_ros.py=31e1087e5d540ebea6a8b064bcb54ccfd280ed02fac6047d2ef33ff44b93d91f`。
- 机器人备份：`/userdata/developer/dashboard/backups/20261129T000858-scan-ray-classification/`；新 Dashboard PID `10971`。
- 实机新鲜扫描样例：序号 `465`、449 个有限命中、0 个正无穷、1 个未知射线（索引 265）。
- Dashboard 完整回归：`341 passed, 8 skipped, 31 subtests passed in 23.04s`。
- 控制器保持 `idle`，左右轮速度均为 0。

### 视觉序列偏移跨 epoch 审计

- Vision Service 新增锚点偏移、相邻间隔和最近锚点诊断，但固定输出 `extrapolation_authorized=false`。
- 部署 SHA-256：`ros_runtime.py=af27cddc033af48a05d6238a441fbdeaacbb8e8c302cc9b4e1662f77adeaf9b5`；Vision PID `16684`。
- 当前运行时尾部 18 个锚点均为 `+79`，相邻间隔一致；没有因此启用外推。
- 新增可复用 `audit-sequence-mapping.py`，跨三份轮转日志解析 2578 个锚点和 5 个 epoch。
- 审计发现偏移跨 epoch 为 `+34/+82/+76/+78/+79`，部分重置阶段出现数百个不同偏移；最新 epoch 也有 2 次间隔不一致。
- 结论：继续只接受厂家精确锚点，保留 `vision_capture_timing_unverified`。
- Vision Service 回归：`37 passed`。

证据：[视觉序列映射跨 epoch 审计](../../../artifacts/vision-sequence-mapping-audit-20261129/report.md)

