# 主动靠近时序只读审计

时间：2026-11-28 22:06（Asia/Shanghai）

## 结论

**有问题：本次审计通过开发质量门，但不能激活运动 profile。** 它证明当前运行中 LiDAR 与视觉元数据能够持续取得，也证明实时历史复制缺陷修复后诊断链不再严重阻塞；它不证明传感器驱动发布前延迟、跨重启最坏值或音频上游时序。

## 结果

- 采集持续 20 秒，HTTP 错误 0。
- 唯一 LiDAR 序号 57 个；ROS header 到 Dashboard 回调延迟最小 `194.8 ms`、中位数 `255.4 ms`、P95 `304.2 ms`、最大 `310.3 ms`。
- Vision 最近 100 个精确锚点的采集到检测结果延迟最小 `79.0 ms`、中位数 `92.6 ms`、最大 `206.4 ms`；审计前后统计一致。
- `passed_for_development=true`；`passed_for_profile_activation=false`。
- 全程运动命令 0、头部命令 0、录音 0。

## 同轮修复

`ApproachPerception` 的 10 Hz 轮询此前每次复制最多 600 条相机帧头历史；`/api/approach/sensors` 和 preflight 也默认携带历史。现在普通运行路径只读取当前状态，只有校准样本接口显式请求历史。实机普通传感器响应由约 `210 KB` 降至约 `14 KB`，preflight 约 `18 KB`；首次审计 20 秒仅得到 13 个唯一 LiDAR 帧，修复后得到 57 个。

## 证据与限制

- 机器可读汇总：[summary.json](summary.json)
- 完整只读采样：[manifest.json](manifest.json)
- LiDAR header 来自 ROS 消息，但其传感器采集语义与驱动发布前延迟未被独立校准。
- 单次启动中的分布不能外推为跨重启安全上界。
- 本产物不修改 `deployable=false`、`motion_allowed=false`，也不发送任何运动命令。
