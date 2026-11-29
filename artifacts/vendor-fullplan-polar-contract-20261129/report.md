# 厂家 FullPlan polar 契约与开发适配证据

日期：2026-11-29（Asia/Shanghai）  
机器人：`192.168.137.169`  
适用范围：单人、静止呼叫者、机器人前半球、空旷实验室开发版

## 二元结论

**有问题。** 仓库已经能够在同一任务内完成“本轮讲话预锁 → 厂家 polar 与仓库人物/LiDAR
几何核对 → 启动 FullPlan → 运行中持续核对 → 原生取消加独立 `MOTION_STOP`”，但尚未在前左、
正前、前右完成真实呼叫、接近和到达停止，因此不能把接口适配完成当作 V2 Target 完成。

## 契约依据

- 厂家《OpenAPI 接口文档 v0.3》给出了 Follow 的 start/pause/resume/stop/status 接口，并明确
  `ID` 为占位字段；start ACK 只代表请求受理，不代表已经找到目标或到达。
- 实机安装的
  `/app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml`
  表明 FullPlan 使用局部规划、Pure Pursuit、障碍检查、目标丢失确认和距离保持；配置速度上界
  `0.30 m/s`、跟随点距离 `0.8 m`。复核原始配置发现独立 StopHold 阈值为 `1.35 m`，
  且人员图像边缘阈值 `70 px` 可提前停止；0.8 米不能当作实际停止承诺。这些是厂家配置值，
  不是仓库独立测得的物理上界。
- 实机厂家二进制字符串与运行关系确认 FullPlan 消费 `/audio_track/polar_target`，字段日志以
  `dist=...m angle=...deg` 输出。已有单人保存帧中，画面左侧人物对应厂家正角，支持开发阶段
  使用“左正右负、角度 degree、距离 metre”的映射；该单样本不能升级为产品级标定。

## 本次实现

- 新增 `development_native_target`，只在严格 `native_target_mapping` 未验证且开发门显式启用时
  使用；严格 profile 仍保持 `motion_allowed=false`。
- `/api/approach/start` 在开发范围内先执行与 `/api/approach/prelock` 相同的当前讲话预锁。
  只有唯一人物、LiDAR 距离、实时头姿和厂家 polar 同时一致才调用既有
  `/start_to_audio_track` FullPlan 会话。
- 启动后沿用既有人员 track/epoch 锁和厂家 polar 几何核对；目标变化、目标丢失、会话异常、
  超时或行程上界触发原生 stop，并并行补发 `MOTION_STOP`。
- 厂家配置的 `0.30 m/s` 仅标记为 `vendor_config_time_upper_bound`；状态中
  `travel_limit_fallback_available=true`，但 `travel_limit_fallback_verified=false`，不冒充独立测量。

## 验证

- Dashboard 全量回归：`353 passed, 8 skipped, 31 subtests passed`。
- 机器人端文件哈希同步：`approach_perception.py`、`approach_person.py`、`dashboard.json` 均与
  工作区一致，见 `artifacts/approach-runtime-audit-20261129T052747Z/report.md`。
- 机器人处于 `is_on_car=0`、`is_on_charger=2`、`is_charging=1` 时调用 start，结果稳定为
  `blocked/charging_or_charger_state_unverified`；`in_audio_track=0`、左右轮速 `0/0`。
- 部署前机器人备份：
  `/userdata/developer/dashboard/backups/before-v2-fullplan-20261129-132304/`；部署后 Dashboard
  PID `25752`。

## 尚未证明

- 厂家 polar 在转头后的前左、正前、前右三点都与 `base_link` 几何目标同号、同距；
- FullPlan 在三方向都能维持同一人物、形成合理路径并停到目标距离带；
- Agent 的 `m1_approach_caller` 已接通运动 start/status/cancel；完整软件链模拟通过，实机 FullPlan
  接近与停止仍无成功证据。

上述三项完成前，项目状态仍为“有问题”，也不应切换到 Navigation 或自研底盘控制。
