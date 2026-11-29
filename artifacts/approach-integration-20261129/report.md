# 前半球接近集成回放与上线记录

日期：2026-11-29；机器人：192.168.137.169。

**有问题：完整软件路径通过，V2 物理成功尚未证明。**

- 发布：`edge-20261129-110034-fa27703-a0fc5af7`，373 文件清单验证通过；Dashboard PID 8616。
- 正向回放：`deploy/audio-agent-edge/test/replay-approach-chain.mjs`，实际发布 stage 的 8 项全部通过。
  两次真实讲话时间绑定；注入旧未闭合轮次；模拟正向到达、运行丢目标、寻人未见人、头姿时序延后、
  延后时目标丢失。只模拟外部原始传感器/厂家执行，不将 ready 或 arrived 写入被测控制器。
- 回归：Dashboard 379 passed / 8 skipped / 40 subtests；Agent 18/18。
- 本轮没有新录音、播放、头部或底盘动作；线上 60 秒只读检查出现 119 个不同雷达序列、0 HTTP 错误。
  视觉计时接口保留 100 个已存在精确锚点，不能将该计数理解为本次新增视频标定样本。
- 真实 18:33 记录：HeadOnly feedback 6、person_observed=false，6.46 秒；进入 Dashboard 后仍无
  足够声源方向，FullPlan 未启动。此项与模拟未见人场景分别记录，不混称实机正向成功。
- 新修复：旧 Gateway turn 不污染新命令；当前时间评估头姿覆盖；完整较早帧仍核对最新人物和厂家
  polar；预锁暂态有界重试；每任务保留寻人和预锁原因。
- 版本核验：Dashboard 本轮四个发布文件与工作区一致。发现旧近期声源缓存遗漏原始分析窗，补发
  `recent_observation.py`；线上 service 与本地一致。DSP 保留原版本，差异是未启用的新算法分支，
  不以“清空所有哈希差异”为理由改变当前实验算法。
- 最终运行审计 10 个文件中 9 个一致，唯一差异为上述保留的 DSP；定位 PID 17827，预热完成、
  采集在线、0 xrun/0 reconnect。Agent wake waiting、控制器 idle、左右轮速 0/0。
- 厂家当前 ROS 参数确认：follow point 0.8 m，独立 StopHold 1.35 m，人员边缘提前停启用（70 px）。
  `arrival_contract` 明确指出当前 1.2±0.2 m 执行判定不满足项目 0.8±0.2 m 验收，尚未修改厂家。

本地原始证据（不入 Git）：`speaker-turns.json`、`preflight.json`、`head-search.json`、
`vendor-motion.json`、`live-60s/`；发布回放报告位于
`deploy/audio-agent-edge/.sync-work/edge-20261129-110034-fa27703-a0fc5af7-approach-replay.json`。
匿名化最小讲话时间 fixture 随测试入库，不包含 PCM、声纹和无关对话文本。

回滚备份：Dashboard `/userdata/developer/dashboard/backups/before-integration-20261129-1900/`；
近期声源缓存 `/userdata/audio_service/backups/before-recent-window-20261129-1910/`；此前 Agent release 保留。

下一步：厂家停止规则与 0.8 米目标对齐，补齐未见人时的有限搜索，再完成前左、正前、前右真实接近。
