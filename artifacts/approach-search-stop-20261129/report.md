# 有限补扫、停止距离与俯仰修正

日期：2026-11-29，Asia/Shanghai。

**有问题：V2尚无前左/中/右真实接近与到达停止证据。** 本轮完成软件补扫、厂家配置重载和有限头部执行验证，没有启动底盘、没有录音或放音。

## 本轮修复

- HeadOnly优先；失败后只在确认停止自有goal时补扫，15秒总预算。Stop取消、借用会话、播放尾声、最新人员/厂家目标变化均有测试。
- 新鲜唯一人物与稳定头姿产生单独补扫证据；不将厂家feedback6改写成5。真实视觉/LiDAR/polar预锁仍决定是否启动FullPlan。
- 厂家StopHold从1.35改为0.8米，关闭图像70px提前停开关；Dashboard目标同步为0.8±0.2米。
- 实机检查发现pitch命令0最终反馈约-3.77°，不符合视觉标定-28.2°。厂家用户配置实际为 `raw_feedback=-command-3.51`，HeadOnly/FullPlan原startup=-25，现统一25；保留厂家yaw PID与俯仰回拉。
- 初版诊断仅等yaw到位，可能误把俯仰尚未开始变化的旧反馈当作稳定。本轮修为必须处于预期俯仰范围后才计稳定时间。
- 同一俯仰命令的机械反馈变化超过0.5°，开发容差改为1°，严格标定profile不改；不是允许任意俯仰偏差。

## 有限头部实测

用途：检查厂家高层转换、左右符号、时间与标定头姿可达性。机器人仍在充电桩上，语音Agent诊断期间暂停，结束后恢复；只发送头部位置，没有底盘命令。脚本 `dashboard/scripts/verify-head-search-actuation.py` 可复用，默认只输出计划，`--execute`才执行，最多五个位置。

最终序列使用pitch命令25、预期原始反馈-28.2±1°：

| yaw命令 | yaw反馈 | pitch反馈 | 到位等待 |
|---|---|---|---|
| 0° | 0.3° | -28.91° | 1.03秒 |
| -38° | -37.3° | -28.73° | 1.24秒 |
| 0° | 0.6° | -28.99° | 1.41秒 |
| +38° | +38.2° | -28.20° | 1.38秒 |
| 0° | 0.6° | -28.91° | 1.85秒 |

五次通过。以上验证执行接口与头姿，不验证看到了用户、目标关联准确率或前半球边缘覆盖。
本地原始产物：`head-actuation.json`、`head-pitch25.json`、`head-pitch26.json`、`head-pitch25-repeat.json`；
机器人同名产物在 `/userdata/developer/dashboard/run/`，每次有独立commands.jsonl。

## 配置与版本

厂家配置文件SHA从 `de2bf3c9646e7aac5ce3f4da75c53425409bf67e4ab440d49a62cf4cd029b3ff`
变为停止修正 `19903a69878d2b09c94a47ea84271a4d641a2e1d18b5284ce3091200bd3f8641`，再变为俯仰修正
`4bf4b13db2fcd1172f6e3a785c159063bc54aa8c1e11b5c6ae83ad338c6ae6bd`。
只重启audio_track_main：2428→11300→31165，保留audio_log_main；六项ROS参数回读一致。
两份可独立回滚receipt：`/userdata/developer/dashboard/run/approach-stop-20261129.json`、
`approach-pitch-20261129.json`。配置重载已证实，FullPlan行为及真实停距仍未验收。

Agent发布 `edge-20261129-113529-fa27703-abdc202c`，373文件清单及组装包10项集成回放通过。
最终Dashboard全套430 passed、8 skipped、76 subtests；Agent定向19/19。最终Dashboard PID10250。
Dashboard备份在 `backups/before-search-stop-20261129-2000` 和 `backups/before-pitch-alignment-20261129-1950`。
最终原子提交门修复备份在 `backups/before-search-stop-gate-20261129-2000`。
现网DSP继续保留原算法，不随本次切换。

最终稳定运行审计：三轮HTTP与服务状态均正常，14个文件中13个一致，唯一差异是有意保留的DSP。
见 `artifacts/approach-search-stop-stable-runtime-20261129/report.md`；控制器idle、双轮0/0，仍在充电桩。

## 下一步

移出充电桩后，先检查前左唯一人物与厂家polar是否一致，取得一次完整实际靠近/停止证据，再验证中、右以及边缘点。当前不要求新采音频，也不重复造厂家规划器。
