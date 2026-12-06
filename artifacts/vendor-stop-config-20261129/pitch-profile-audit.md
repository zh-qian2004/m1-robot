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

## 2026-12-05 FullPlan 与头部控制分离

15:24 和 15:25 两轮均在 `/start_to_audio_track` 接受启动后由 MCU 收到回中指令，随后视觉极坐标报告丢失，底盘轮速未起步。厂家的 Action 定义将 HeadOnly 和 FullPlan 设为互斥，暂停服务只适用于 HeadOnly。两种模式共用头部发布者和控头函数。

已核对实机的 `audio_track_main` 与本文上方的 SHA-256 一致。离线候选只跳过 FullPlan 启动处 `0x53a34` 的控头初始化，以及 FullPlan 停止处 `0x5453c` 的头部复位。前者同时创建 100 ms 的头部控制定时器。HeadOnly 的独立调用点 `0x549b0` 和 `0x54ef8`、FullPlan 的规划定时器与停机调用均保留。

候选由 `dashboard/scripts/patch-vendor-fullplan-head.py` 生成到新文件。实机验收需验证 FullPlan 启动、运行和停止期间没有向 MCU 发送头部指令，并验证 HeadOnly 仍能单独控头、FullPlan 仍能靠近和停稳。

### 实机安装与验证

- 2026-12-05 15:41–15:43，安装 SHA-256 `e607a3c71041d2b7b1d1470d8f7340c0b02bee83488f0938ee2fa0d6b864a74e`。原版与部署回执在机器人 `/userdata/developer/dashboard/backups/fullplan-no-head-20261205-154155/`。
- 仅在隔离验证进程中把厂家头部与底盘速度输出重映射到测试话题。HeadOnly 启动到停止发出 25 条头部指令，FullPlan 启动到停止发出 0 条。942 帧轮速数据均为双轮 0。
- 正式 PID `27968` 恢复原启动参数与正式 ROS 话题。FullPlan 和 HeadOnly 接口均就绪、处于空闲。厂家 StopHold 实机回读 0.30 米。
- 隔离测试日志出现一次 iToF 点云接收超时。实际靠近、避障及停止距离仍待现场验证。

### 15:45 靠近未起步与厂家点云恢复

- 任务 `78ab2412d6bc484197c0004a0e32123d` 启动 FullPlan 后锁定约 1.17 米的人物，进入 FollowAvoid。规划器先报告空路径、发布零速度，随后因 iToF 点云超时退回 Idle。终止阶段连续停稳反馈未达到阈值，Dashboard 触发急停。
- 原始 `/HardwareItof/point_cloud` 有数据，`/tof_selected` 没有发布者。15:48:32 启动厂家 `pointcloud_processor_node`（PID `2151`，SHA-256 `cccd554d8cebd12b8658561fae6ee480ec503ea1e679d5eaaba18059f1c39bf2`），恢复 `base_link` 下的 `/tof_selected`。日志在机器人 `/userdata/developer/dashboard/run/factory-itof-20261205-154829.log`，如需停止可向该进程发送 SIGTERM。
- 保持急停并隔离速度输出的复测中，FullPlan 已订阅这一路，运行期收到 30 帧有效点云，iToF 看门狗没有超时。厂家启动扫描在隔离话题上发出 18 条非零速度，803 帧实机轮速均为零。验证记录在 `/userdata/developer/dashboard/run/factory-itof-fullplan-20261205-1548.json`，正式话题恢复后仍保留急停。点云融合启动期间有 TF 历史外推告警，实机靠近与停车距离待验证。

### 15:59 解除急停后的实机靠近

- 用户确认场地已清空并授权测试。连续停稳反馈确认后重启 Dashboard 清除上轮停止故障锁。首次构图未让厂家锁定人体，手动调整头部后用有效厂家目标约 0.98 米、机身方位约 −45° 发起单次靠近。本轮由 Dashboard 直接调用，无语音录制或播放。
- 操作 `10ce3d415fb747d0b257f11d60e9743d` 实机起步，厂家记录前进及转向速度，轮速反馈线速度样本最高约 0.30 m/s。iToF 点云进入实际融合，末段记录 `tf_ok=18, tf_fail=0`。
- 厂家随后因人物关键点不足和 ReID 无匹配停止输出有效目标。Dashboard 发出停止，4 帧连续反馈确认双轮 0；`native_target_unavailable` 终止，急停保持解除且厂家会话空闲。应用 odometry 在本轮不可用，无法确认累计位移或 0.30 米到达。实机记录 `/userdata/developer/dashboard/run/fullplan-field-test-20261205-155908.jsonl`。
- 用户现场确认底盘确实移动到了目标附近，并观察到姿态变化后头部没有继续跟随。15:59:15–17 的厂家极坐标相对头部方位约从 −47° 变到 +3° 后丢失，期间 MCU 日志没有新的头部控制回调。现场观察确认实际靠近，未提供独立的停距测量。

### 17:29 丢目标与厂家跟踪输出核查

- 协议路径和失败条件已在 15:24、15:25 和 15:59 的记录中复现。当前实机 FullPlan 仍使用不控头的版本。17:29，FullPlan 起步后的厂家人物相对头部方位由约 5° 增至 56°，人物框左缘多次贴到画面边界。17:29:23.806，厂家视觉目标看门狗确认丢失。Dashboard 发出独立停止，停稳后以 `native_target_unavailable` 结束。
- 17:48 仅用 `/audio_track/follow_polar_control` 启用厂家感知，订阅 `/vision/follow_detect_result` 和 `/audio_track/polar_target`，两个轮速均为 0，完成后释放感知。前者收到 `[15, 0.6651, 0.0793, 0.9904, 0.9143, …]`，与厂家日志 `acquired id=15` 一致。人物框接近画面右缘时，厂家极坐标方位为 −49.161°。前者空数组或负编号表示当前不可跟随。厂家 HeadOnly 与 FullPlan 共用会话，单独的视觉跟随规划器也会发布底盘速度，因此需要通过厂家高层 `/ControlHeadMotion_topic` 独立使用现有视觉跟踪结果。

### 视觉控头接入

- 厂家跟踪结果由现有 ROS 执行器接收。独立线程只处理最新观测，在 FullPlan 会话内锁定首个本轮新鲜跟踪 ID；停车、丢失或 ID 变化时停止更新头部位置。首版仅校正水平朝向，俯仰使用已核查的反馈换算保持。底盘状态机没有新增控头等待。
- Dashboard PID `7258` 已加载此版本，回退备份位于机器人 `/userdata/developer/dashboard/run/visual-head-follow-Lh6cNX/original`。实机仅启用厂家感知，Dashboard 收到目标 ID `15`，空闲时头部跟随后端发出 0 条命令。释放感知后 FullPlan 就绪，双轮 0。机器人上报充电中，边走边控头及实际停距留待实机验证。

### 18:39 控头未锁定的边界框问题

- 厂家锁定 ID `18` 后，Dashboard 控头状态仍未绑定 ID，未发出控头指令。厂家的 `FollowDectector::normalize_bbox_fast` 直接归一化跟踪矩形，`build_follow_result_with_kpt_vis` 将矩形写入跟随结果。现场登记 JPEG 的尺寸为 640 × 640，跟踪日志的 16 个检测框中有 13 个下边界超过 640。
- 用上述日志坐标重构消息，原解码器接受 3 帧，加入可见区域裁剪后接受 16 帧。修正保留原跟踪 ID，空状态、非有限坐标和完全出画的框仍按无目标处理。Dashboard 状态新增裁剪和拒绝计数，用于下轮区分厂家未输出、越界框和控头执行问题。历史原始数组未持久化，无法确认该轮每个消息的丢弃原因。

### 18:49 厂家跟踪停更与头部行程

- 操作 `1592ed0f483a4761a51f2ac2cbd4787c` 期间 Dashboard 成功锁定厂家 ID `18`。声源转头在 18:49:18.838 请求 yaw −38°，厂家控制日志在 18:49:19.577 记录实测 −38°。靠近现场的后续 MCU 记录未见新控头指令，任务结束后读回 −37.6°。目标偏右时要求更负的 yaw，已经无继续转动的行程。
- 厂家 `follow.log` 同一 ID 的两次更新为 18:49:26.913、18:49:28.005。此间 `multitask_detector.log` 至少记录 11 次人体检测成功，高分辨率图像连续抵达；厂家极坐标输出间隔为 1.202 秒。厂家看门狗于 18:49:27.662 判定目标超时，Dashboard 于 18:49:28.203 发出独立停止。断点可定位到厂家检测结果送往人物跟踪输出的阶段，恢复后仍为 ID `18`。
- 资源监控在 18:49:27、18:49:28 记录整机 CPU 为 96.4%、97.8%。这与断更时间重合，历史日志缺少跟踪线程的调度、锁等待和队列状态，无法区分具体阻塞机制。

### 厂家跟踪器对重复启用消息的依赖

- 19:08 靠近期间，厂家检测器在跟踪的 1.21 秒空窗中完成了 11 帧人体检测，极坐标间隔 1.322 秒，FullPlan 的 0.60 秒看门狗先触发。恢复后仍为 ID 18。该轮没有保存 `/vision/follow_detect_flag` 的接收时间。
- 已核对实机插件与归档二进制的 SHA-256 一致。`MultitaskDetector::detect()` 发布进程内快照，`FollowDectector::Det()` 用现有 30 毫秒定时器读取快照。旧实现每处理一帧都会清零 `inferFlag`，然后依赖 `AudioTrack` 再次发送 `/vision/follow_detect_flag` 才读取下一帧。共享快照持续更新时，启用消息一旦断更，跟踪也会停更。
- 停稳后的同条件单次启用对照中，旧版只发布 1 条跟踪结果，随后共享快照又更新 18 帧，跟踪消费序号停在首帧。候选版在同样只收到 1 条启用消息的情况下处理了 11 个不同快照并发出 11 条结果，最大输出间隔 397 毫秒。两轮停机后策略均回到 0，前后轮速反馈均为 0。画面无人，验证范围为持续处理和发布跟踪结果。
- `dashboard/scripts/patch-vendor-follow-snapshot.py` 只替换版本匹配的插件在 `0x37bf74` 的一条 ARM64 指令。定时器、策略停止条件、快照年龄校验和帧序号去重均使用厂家原逻辑。首次重启触发健康回滚，原版重启也需重新发送一次既有 `/vision/multitask_detect_flag`。恢复启用后候选版成功加载，PID 2175，原版、候选、部署回执和实机验证日志位于 `/userdata/developer/dashboard/backups/vendor-follow-snapshot-NkkbEg/`。
- 通过 Dashboard 正式感知准备接口启停的静态复测中，厂家跟踪连续发布 16 条结果，最大间隔 201 毫秒，极坐标发布 17 条。约 0.50 秒内厂家启用消息接收计数保持不变，跟踪仍处理了 5 帧新快照。场景无人，极坐标均正确报告无有效距离。接口确认释放感知，双轮反馈为 0。

### 19:40 靠近的行程保护与近距测距

- 操作 `b8b8988e32c94b4eb4befd063c20c366` 锁定 ID 7，运行期间正距离极坐标最大间隔 232 毫秒，最近一帧报告 0.335 米。随后同一目标的检测框由约 612 像素高缩至 352 像素，距离从 0.520 跳到 1.285 米。已核对同版本插件的 `AudioTrack::parseVisionResult`，其常用分支以归一化人体框对角线 `d` 计算 `1.8 / d - 1.0`。日志显示约 33°/秒的近距转向和 +38° 头部限位约 7 秒重合，厂家在末段报告右前近障碍并进入 `RecoveryEscape`。
- Dashboard 当时订阅 `/odom_combined`，未获得厂家 `/audio_track/odom_combined`。结束回执的 3.42 米是按厂家配置速度与运行时长算出的上界，3 米检查在发停止请求时触发。厂家稀疏轮速日志对 19:40:56.532 至 19:41:05.784 的积分约 1.49 米，供对照使用。
- 实机隔离 ROS 域复用当前厂家 FullPlan，向隔离节点提供模拟轮反馈和 IMU。厂家在 `/audio_track/odom_combined` 发布 `odom_combined → base_link` 的 `nav_msgs/Odometry`，28 个样本的消息头时间戳为 0。新版 Dashboard 成功接受本轮新鲜样本并读取到非零位置，厂家会话正常停止。Dashboard 改为订阅该话题，只对这个厂家流以本轮单调收件时间判断零时间戳样本新鲜度。3 米预算用已覆盖段的里程和未覆盖段的时间上界，15 秒限时和独立停稳确认继续生效。

### 20:02 FullPlan 起步目标跳变

- 实机日志中声源控头请求 yaw 38°，视觉在首两笔规划目标之间持续跟踪 ID 7，角度约从 8° 变到 6°，距离约 1.03 米。厂家 `target_point` 从 `[1.02, 0.15]` 跳到 `[0.72, 0.71]`。原轮缺少同步头姿读数。隔离 ROS 回放保持底盘里程计为零，延后送入头姿即得到 `[1.02, 0.14]` 到 `[0.73, 0.72]` 的跳变。
- [候选生成脚本](../../dashboard/scripts/patch-vendor-fullplan-head-feedback.py) 以已分离控头的厂家可执行文件为输入。每轮 FullPlan 启动时重置头姿就绪状态。硬件反馈回调写入厂家范围内的 yaw 后发布就绪状态。有效距离的视觉消息等到就绪才进入厂家原有目标换算，使用原有反馈和定时器。
- 隔离验证中，缺头姿和超范围头姿均未产生跟随点，首个有效头姿到达后第一笔人物坐标为 `[0.73, 0.72]`。下一轮使用居中头姿正常生成目标。两轮 FullPlan 发出零条控头指令，单独启动 HeadOnly 仍有控头输出。
- 20:59 实机已加载 SHA-256 `fada4dee95c7784ad48076a1407df69bcb6c43fb173a22606fc486b166d0652a`，两种 Action 均就绪，双轮反馈为零。部署与回滚材料在机器人 `/userdata/developer/dashboard/backups/fullplan-head-feedback-yzcft75s/`。本次实机验证保持静止，实际起步轨迹待复测。

### 21:01 左绕选点与 0.50 米停止阈值

- 起步时人物和跟随点的方位均约 47°。到 `21:01:44.368`，人物约在车头左侧 12°，跟随点跳到左侧 52°，同期厂家报告前方约 0.60 米有障碍。至 `21:01:49.573`，人物已在右侧约 28°，跟随点仍在左侧约 42°。视觉持续跟踪 ID 8。
- 厂家 `findSafeFollowPoint` 在 `0x10ba48–0x10ba60` 保存本轮跟随点在当时车体坐标中的方位。在 `0x10b714–0x10b758`，上一轮的方位直接与当前车体坐标中的候选角度比较，车身转向后未重投影。平滑项权重为 0.30，会继续偏好相同的车体相对方向。障碍净距在打分前筛选，现有日志未保留原始点来源，无法确定是哪一物体引起首次绕行。
- `21:01:51.166` 厂家雷达超时进入 Idle，约 3.2 秒后恢复跟随。视觉最小上报距离为 0.568 米，最终由 Dashboard 的 15 秒限时收尾。这条轨迹在 0.50 米门槛下也不会触发到达。
- 厂家跟随距离和 StopHold、Dashboard 默认值与验收中心统一设为 0.50 米。隔离 ROS 对照中，0.52 米维持跟随，0.49 米触发 `FollowAvoid: TooClose -> TargetClose`，日志回读 `D=0.50`。该回放验证范围为厂家状态转换，实际停车距离需动态实测。
- 厂家 PID `12396` 回读两项距离均为 0.50 米，Dashboard PID `12794` 回读默认距离 0.50 米和验收带 0.45–0.55 米。重载后双轮反馈均为零，备份和回执位于机器人 `/userdata/developer/dashboard/backups/arrival05-7ik4wq9a/`。

### 跟随点平滑项修正

- [候选生成脚本](../../dashboard/scripts/patch-vendor-fullplan-waypoint-frame.py) 在每轮选点后通过厂家坐标变换保存跟随点的 `odom_combined` 坐标，下轮选点前投回当前车体坐标再计算角度。原有会话重置清除历史标记。里程计变换不可用时，按厂家无历史点分支打分。障碍净距筛选和各项权重沿用现有配置。
- 隔离 ROS 前后对照固定人物位置并模拟约 39° 转向，使用调高的平滑权重放大差异。转向后人物相对方位为 38.82°，旧版跟随点为 −1.15°，候选版为 38.93°。
- 以实机默认权重单独回放，直行跟随点为 `[1.00, 0.00]`。在前方增加模拟障碍后，跟随点转到 `[0.62, 0.36]`，距模拟障碍点最近约 0.30 米。
- 21:23 已在停稳实机加载 SHA-256 `778ef489bdeb27ca4963e02320bae23172775aa3acb327a4caf17a7c0e71ca12`，进程 PID `25663`。FullPlan 和 HeadOnly 均就绪，厂家和 Dashboard 回读 0.50 米，双轮速度为零。备份在机器人 `/userdata/developer/dashboard/backups/fullplan-waypoint-frame-s23iuhwc/`，实际靠近轨迹待复测。
