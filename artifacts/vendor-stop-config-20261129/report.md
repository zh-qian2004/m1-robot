# 厂家 FullPlan 停止距离配置链（只读调查与工具验证）

调查对象为 `192.168.137.169`，本调查没有写机器人配置、重启服务、发送动作或采样。独立配置工具在仓库实现；实际应用及重启由主 Agent 统一执行。

## 当前不一致

`artifacts/approach-integration-20261129/vendor-motion.json` 的 ROS 运行参数与本次只读下载的厂家 YAML 一致：

| 参数 | 当前值 | 0.8 m 实验室方案 |
|---|---:|---:|
| `data_source.follow_distance_` | 0.8 m | 0.8 m |
| `data_source.stop_hold_distance_threshold_` | 1.35 m | 0.8 m |
| `data_source.enable_head_buffer_stop_` | true | false |
| `data_source.head_buffer_stop_thresh_` | 70 px | 保留 70，开关关闭后不参与停止 |

`follow_distance_` 是跟随点的偏置，不是最终停止阈值。厂家的 YAML 注释说明 `path_follower.personSlowRange_` 的减速区间共用 StopHold 的进入距离；只改仓库外层控制器或只看 follow_distance=0.8，不能证明厂家会接近到 0.8 m。关闭像素停止分支是为了防止人体图像大小先于实际距离触发停止；厂家距离停止、规划和障碍处理继续使用。

## 为什么不只 SetParameters

厂家可执行文件（只读下载，未修改）：

- `/app/joyin/bin/audio_track/install/audio_track/lib/audio_track/audio_track_main`
- SHA-256：`5fb4256ba1158015ad8adfa7248e15b8c4f8f54d4b06fac59aabfac64474b202`
- AArch64 ELF，无 `.symtab`；利用 `.eh_frame` 边界、字符串引用与直接调用点检查。
- `0xfe828` 开始的参数装载函数同时读取上述四项。stop_hold 的字符串引用点为 `0xff0f8`；enable_head_buffer 为 `0xff148`；head_buffer_thresh 为 `0xff198`。
- 该参数装载函数仅找到一个直接调用点 `0x498c8`，位于节点构造过程 `0x494d8` 内。
- `startPlannerRuntime` 所在函数 `0x5390c`（由其日志字符串识别）没有调用该参数装载函数。
- `PlannerDataSource constructed (grid_map=%s, head_buffer_stop=%s).` 在 `0x103144` 构造函数中；`FollowAvoid: TooClose -> ... dist=%.2f D=%.2f head_buffer=%d P=%d` 可用于后续真实运行阶段核验。

这是使用厂家持久 YAML 并重启该节点的依据。它不等于已经通过实际改参实验彻底排除任何动态刷新路径，但不足以支持“ROS 参数服务返回成功即模块已刷新”的结论。

## 厂家启动与监督机制

调查时 `audio_track_main` PID=2428、PPID=1、cwd=`/`；`audio_log_main` PID=2426。前者 argv：

```text
/app/joyin/bin/audio_track/install/audio_track/lib/audio_track/audio_track_main --ros-args --params-file /app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml
```

- `/app/joyin/run.sh:248` 经 `start_audio_track.sh start` 启动本栈。
- `/app/joyin/bin/audio_track/start_audio_track.sh` 支持 `start|stop|restart|status`。restart 只涉及本栈的 `audio_log_main` 与 `audio_track_main`，但 start 会删除该栈旧的 humble 日志，执行前应保存日志。
- `/app/joyin/watchdog.sh` PID=1699，10 s 周期；`NOT_RESTART_LIST` 明确包含 `audio_track`。该节点退出时只记录告警，不自动拉起，不需要停止整个 watchdog。
- 更小范围的选择：保存 PID2428 的原 argv、cwd、环境，在退出空闲节点后只启动 `audio_track_main`。继续使用原厂家可执行文件和 params-file，保留 PID2426，既无需整机重启也不会清理旧日志。启动环境须复用原进程环境，不能仅凭 Dashboard 的 ROS 环境猜测。
- 厂家脚本的基础环境为 `/opt/ros/humble/setup.bash` 和 `audio_track/install/setup.bash`，`/opt/ros/humble` 指向 `/middleware/humble`。

## 可回滚工具

`dashboard/scripts/configure-vendor-approach.py` 使用 Python 标准库完成 plan/apply/rollback；verify 在机器人现有 ROS 环境下使用 rclpy GetParameters。工具不发动作、不 SetParameters、不重启进程。

```bash
python configure-vendor-approach.py plan
python configure-vendor-approach.py apply --expect-sha256 <plan输出的before_sha256> --receipt /userdata/developer/dashboard/run/vendor-approach-config-backup.json
# 由部署流程独立重启 audio_track_main 后：
python configure-vendor-approach.py verify --receipt /userdata/developer/dashboard/run/vendor-approach-config-backup.json
# 如需回滚：
python configure-vendor-approach.py rollback --receipt /userdata/developer/dashboard/run/vendor-approach-config-backup.json
# 回滚后同样需要独立重启，使恢复的文件被重新装载。
```

apply 在写 YAML 前独占创建 receipt，保存原始字节、前后 SHA-256、四个预期参数以及原进程 PID/start_ticks/argv。修改保留原注释、换行、权限和属主；参数范围严格定位在唯一 data_source 节中。若文件与 plan 不一致，或 receipt 已存在，拒绝覆盖。rollback 校验原备份哈希，并拒绝覆盖应用后第三方新增修改。

核验分三个层次：

1. `config_matches`：持久文件与候选哈希一致。
2. `runtime_reload_verified`：文件一致，唯一 audio_track_main 的 PID 和启动时钟均更新，argv 仍使用同一 params-file，且真实 ROS GetParameters 的四项值匹配。仅参数回读匹配不能通过。
3. `module_behavior_verified=false` 与 `physical_arrival_verified=false`：配置重新装载不等于完成实际运动验收。后续 FullPlan 运行时应检查模块构造日志已关闭 head_buffer_stop、TooClose 的 `D=0.80`，并结合真实视觉/LiDAR 与停止位置评价到达。工具不会把第2项冒充第3项。

本次真实厂家 YAML 原 SHA-256：`de2bf3c9646e7aac5ce3f4da75c53425409bf67e4ab440d49a62cf4cd029b3ff`；计划候选 SHA-256：`19903a69878d2b09c94a47ea84271a4d641a2e1d18b5284ce3091200bd3f8641`。plan 只有两项变化：1.35→0.8 与 true→false。

## 验证

`python -m unittest discover -s dashboard/tests -p test_configure_vendor_approach.py -v`：9 项通过。覆盖精准作用域、CRLF/注释保留、重复/缺失参数拒绝、距离合法性、原字节恢复、陈旧 plan、备份不可覆盖、第三方更新保护、参数回读与新进程核验分离、进程匹配。另对只读下载的完整厂家 YAML 成功执行 plan。
