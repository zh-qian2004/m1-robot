# 厂家 FullPlan / HeadOnly pitch 配置核查

本轮只读检查厂家 YAML、已下载 ELF 及机器人补偿配置。没有启动或修改硬件；物理命令测试由主 Agent 独立执行。

## 结论

厂家已有“启动到指定 pitch、运行时偏差过大则回拉”的实现，无需另写 pitch 控制器。HeadOnly 与 FullPlan 各有独立 profile，应把两者的 `startup_head_pitch_cmd_` 统一成与标定姿态匹配的命令值，同时保留厂家 yaw PID 与人物追踪。

当前最小候选为 `head_only.startup_head_pitch_cmd_=25`、`head_plan.startup_head_pitch_cmd_=25`；保留原 `pitch_realign_thresh_deg_` 的 10.0°/7.0°。这两个回拉阈值是厂家内部的偏差触发条件，不等于视觉标定 profile 的使用范围，也不应因为想通过外层严门就盲目收紧，造成额外头部运动窗口。

## 发布路径：整数度，直接 ×10，没有额外翻转

针对 SHA-256 `5fb4256ba1158015ad8adfa7248e15b8c4f8f54d4b06fac59aabfac64474b202` 的 `audio_track_main`：

1. `head_only` / `head_plan` 在节点构造阶段装载，参数 loader `0xfe484` 经 `0x1020b8` 使用 `Parameter.as_int()`，存入 signed int16。25.6 这样的浮点 YAML 不是可用配置，不能假定自动保留小数。
2. FullPlan `startPlannerRuntime`（`0x5390c`）在 `0x53a2c` 调 `applyHeadProfile`（`0x52f64`）；HeadOnly 也调用相同 profile 应用函数（调用点 `0x54994`）。
3. FullPlan 随后调用 `startHeadMotionRuntime`（`0x53380`），它调用 `setHead`（`0x52df8`），参数是 yaw=0、pitch=profile 整度值。
4. `setHead` 仅将两轴整数度 ×10，构造 `Int16MultiArray`，发布到 `/ControlHeadMotion_topic`。publisher 创建时的 topic 字符串在 `0x3557c8`；成员位置为节点 `+0x3a8`。
5. 所以 startup=25 的启动消息是 `[0, 250, 0, 0]`。厂家不会在这条发送路径再把 pitch 取负。此前默认 -25 会发送 -250，而不是“物理反馈 -25°”。
6. 运行时 `loopHeadMotionCmd`（`0x56038`）约每 100 ms 执行；比较内部反馈 pitch 与 profile 整数度。超出 `pitch_realign_thresh_deg_` 才将 pitch 重新写为 profile×10，并保留当前 yaw。日志为 `Head tilt deviation excessive, Re-pitch head. Now=... target=...`。

## 比较域：不是原始硬件 pitch

`PlannerDataSource` 的 `/HardwareHeadPosition_topic` 回调由 GOT `0x569ae0` 指向 `0x1082a8`。

该回调读 `data[2] / 100` 作为原始 pitch。若 `head_motor_pos_dir_flag > 0.001`，其内部角度是：

```text
vendor_pitch = -raw_pitch_deg - head_pitch_compensation
```

否则为 `raw_pitch_deg - head_pitch_compensation`。这是反馈转换，不是在发布命令时翻转。

配置加载优先选择 `/userdata/joyin/config/control/miniBotMotionCoreParam.json`（存在时日志 `Using user head config`）。本机这个文件及 `/private/hw/control/...` 的相关值均为：

```json
{"head_motor_pos_dir_flag": 1.0, "head_pitch_compensation": 3.51, "head_yaw_compensation": 0.3}
```

厂家包内 fallback 的 pitch 补偿为 2.71、yaw 补偿为 13.2，**不能拿 fallback 值代替正在优先使用的用户配置**。

因此原始 pitch=-28.47° 时，厂家内部看到 24.96°。它与 startup=25 差 0.04°，与 startup=26 差 1.04°，均不会触发原 7°/10°回拉。若无执行误差，startup=25 理论对应原始反馈 -28.51°，更接近现有标定参考 -28.2°；26 理论为 -29.51°。

主 Agent 本轮实际测得 command25 到位后约 -27.59°，command26 约 -28.47°、转 yaw 后可到 -28.91°，且命令发布后 0.7 s 曾仍收到旧稳定反馈。因此不能用发送后短暂“稳定”判断已到位，也不能把理论转换冒充实际执行精度。主 Agent 选择25，保留严格 profile 的原0.5°范围，并单独处理 development 模式容差。

## 工具扩展

`dashboard/scripts/configure-vendor-approach.py` 新增可选 `--head-pitch <int>`，默认 None，不改变 head profile。指定后只改两个 `startup_head_pitch_cmd_`；yaw PID 与回拉阈值原样保留。verify 同时检查原四项停止配置与新增两项真实 ROS 参数。

```bash
python configure-vendor-approach.py plan --head-pitch 25
python configure-vendor-approach.py apply --head-pitch 25 --expect-sha256 <最新plan原hash> --receipt <新的pitch备份路径>
# 独立重启厂家节点后：
python configure-vendor-approach.py verify --receipt <新的pitch备份路径>
```

停止距离已应用时，新 receipt 必须以当前文件为备份；不能覆盖上一份 stop receipt。新 receipt 的 rollback 只撤销本次 pitch 变更、保留之前已成功应用的 0.8 m 停止配置。

独立测试由9项扩展为12项并全部通过，新增覆盖默认不动head、只改两个启动参数、不允许浮点pitch、缺失profile拒绝，以及两阶段receipt回滚隔离。
