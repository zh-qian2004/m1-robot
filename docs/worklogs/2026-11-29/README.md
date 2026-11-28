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

