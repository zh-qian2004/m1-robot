# 2026-11-29 工作日志

项目 Target：**用户叫一声机器人，机器人能主动靠近用户。**

## 当前结论

**有问题。** 正前方固定前进 MVP 已于 02:09 实机通过；当前 Target 已升级为前半球 V2。新的缺口是前左/正前/前右尚未形成“本轮呼叫 → 声源引导 → 唯一人物与 LiDAR 预锁 → 厂家 FullPlan → 到达停止”的独立端到端成功证据。

## 已完成

### Agent 交互中的“靠近我”MVP

- 新增前台工具 `m1_approach_caller`，把“过来”“靠近我”“到我这里来”绑定为一次固定 `1500 ms` 的 `move_forward`，随后由 Dashboard 自动停止。
- 工具结果明确记录 `scope=single_caller_directly_ahead`、`localization_used=false` 和 `precise_arrival_confirmed=false`，不把实验室演示描述成自主定位导航。
- 当前多传感器闭环工具 `m1_approach_person` 改为显式环境变量 opt-in，不再与 MVP 意图竞争。
- 同步了当前 Qwen Agent 的 M1 工具接口，修复旧 bundle 覆盖新主程序后缺少 `observeGatewayEvent()` 的发布兼容问题。
- 修复 `sync-edge.ps1` 在 Windows PowerShell 5.1 下使用新版 SHA-256、UTC 日期和无 BOM JSON API导致无法发布的问题。
- 修复运动预检读取完整 Dashboard 状态超过 24 KB 后被截断、进而永远得到 `charging_state_unknown` 的问题；新增内部 `locomotionState()`，普通状态工具仍保留原大小限制。
- 本地定向测试 `3 passed`；最终部署版本 `edge-20261128-165331-fa27703-8add1ed3`，端侧 Gateway 与 Qwen 后台均为 `ready`。
- 部署冒烟确认 `m1_approach_caller` 已注册。机器人当前在充电桩上，调用明确返回 `robot_charging`，没有发送运动。
- 下一步唯一现场事项写入 [`FIELD_TODO.md`](../../../FIELD_TODO.md)：移出充电桩、装上轮式底座、站在正前方说一次“过来”，反馈是否移动。

### 唤醒服务发布依赖恢复

- 首次 MVP 发布后用户报告无法唤醒；日志直接定位为 `Cannot find module 'sherpa-onnx'`，并非麦克风、Gateway 或模型离线。
- 根因是端侧精简 bundle 的 `package.json`/锁文件遗漏了唤醒运行依赖；补回固定版本 `sherpa-onnx 1.13.8`。
- 发布同步从只复制 `*.mjs` 改为同时复制 M1 的 `*.py`，修复 `display-text-worker.py` 同步遗漏。
- 新版本安装 182 个运行包后成功激活；Agent 日志确认 `text_display ready`、`wake_word waiting`，未再出现当前版本的模块缺失错误。

### 唤醒原生后端发布配置恢复

- 用户再次报告无法唤醒时，麦克风、8093 输入、Gateway 和 Agent 进程均在线，但运行进程环境中没有任何 `M1_WAKE_*` 变量；根因是本仓库的边缘 bundle 用旧 `m1-robot.config.edge.json` 覆盖了开发仓库的新配置。
- 将 `M1_WAKE_WORD_PYTHON`、`M1_WAKE_ASR_MODEL_DIR`、唤醒开关和中文实时输入配置同步回可复现 bundle；首次发布随即暴露同步器只复制 `.mjs/.py`、漏掉原生 ASR 必需的 `wake-asr-onnxruntime.conf`，已将该文件加入发布清单。
- 最终激活版本 `edge-20261128-172549-fa27703-0bf4e830`。截至 01:32，原生 Python worker 持续运行，监督器 `healthy`，检测器 `ready=true`、ASR 兜底 `fallbackReady=true`、`lastError=null`、`restarts=0`。
- 用机器人自扬声器播放一次“你好M1”只触发了 ASR 兜底调用，没有产生唤醒；由于机器人自身回声抑制会改变/抑制这一路信号，该结果只证明兜底链实际工作，不能作为外部真人唤醒的正负验收。

### 扬声器音量策略与启动恢复

- 将 Agent 和 Dashboard 的听感音量范围从 `0–35%` 调整为 `0–60%`；实机映射确认 `60%=-5 dB`。
- 设置 `startup_percent=40`，实机映射为 `40%=-15 dB`；Dashboard 页面和 dB 上限同步更新。
- `ensure_media_audio.sh` 现在等待共享麦克风 PCM 新鲜度恢复后才设置 DAC，并在设置后回读校验。
- 真实重启测试首次暴露维护脚本没有传 `ALSA_CONFIG_PATH`，导致 `m1_shared_capture` 不存在、进程存活但无 PCM；已补上共享 ALSA 配置并把“新鲜 PCM”纳入成功条件。
- 修正后再次实测：`media_audio` PID `10778`，Audio Service `status=ok`，输入在线、帧年龄约 `58 ms`，DAC `40%/-15 dB`，Agent `wake_word waiting`。
- Agent 发布版本为 `edge-20261128-170647-fa27703-b18b0054`；Dashboard 备份位于 `/userdata/developer/dashboard/backups/20261129T0105-volume-policy/`。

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

### 前半球 V2：呼叫方向、转头后几何与 LiDAR 自恢复

- 确认厂家已有 `audioLocationHeadControlTree`：唤醒时读取 `audio_angle`、转成有符号角度并限幅到 ±38°，因此仓库复用厂家高层动作，不直接发布低层头部电机话题。
- 新增 `POST /api/approach/direction`：只从本轮 utterance 的确定时间窗选取一致声源观测，生成稳定 `call_event_id`；背后方向返回 `caller_behind_not_supported`，不移动。
- 新增 `POST /api/approach/prelock`：短暂准备厂家 polar 生产者，仅使用转头后的新鲜视觉/头姿/LiDAR 做单人预锁，不启动 FullPlan 或底盘。
- `PersonFusion` 新增稳定头部 yaw 补偿：经验相机方位加实时 yaw 差后再与机身固定 LiDAR 关联；头姿在融合窗内变化、超出开发角度或 pitch 离开标定姿态均拒绝。
- 新增单人实验室 development timing 门；它允许 80 ms 有界 receipt-time 参与首版演示，但输出保留 development scope，严格产品标定门仍未被宣称完成。
- 新增 `/lidar_enable`（`std_srvs/srv/Trigger`）自守护：scan 超过 0.8 秒未更新时最多每 5 秒请求一次，禁止重叠请求，记录接受/拒绝/超时和最近 scan。
- 实机首次检查时 scan 缺失；恢复器成功调用一次后，scan 序列持续增长，约 447 个有效点，`lidar_recovery.scan_fresh=true`。
- 最终部署 Dashboard PID `19834`；`/api/approach/direction` 冒烟验证返回新 schema 且 `movement_started=false`，本轮未启动 FullPlan 或底盘。
- `/api/approach/prelock` 无效讲话冒烟确认厂家 `/audio_track/follow_polar_control` 可成功启用并由本次请求成功关闭；收尾 `perception_prepared=false`、控制器 `idle`、双轮速度 `0/0`。
- Dashboard 完整回归：`351 passed, 8 skipped, 31 subtests passed`。

设计说明：[前半球呼叫者预锁 V2（历史设计）](../../history/caller-prelock-v2-2026-11-30.md)

### Agent “过来”入口切换到 V2 预锁

- `m1_approach_caller` 不再执行正前方固定 `1500 ms` 前进；它现在精确绑定当前 tool-call 的
  turn utterance，并调用 `/api/approach/prelock`。缺失可信上下文、方向或人员锁时保持停止，
  不会静默退回盲目前进。
- 工具只返回 `call_event_id`、讲话分析窗、粗方向、人员/LiDAR 目标、厂家一致性门和失败原因；
  `locked` 明确只表示预锁候选，不表示机器人已经移动或到达。
- 修复发布覆盖清单，确保仓库版本的 `approach-context.mjs` 与 `robot-tools.mjs` 一起进入 release，
  避免本机测试逻辑被上游副本覆盖。
- 本机端侧工具回归 `5/5` 通过；发布版无上下文 fail-closed 冒烟返回
  `trusted_voice_turn_unavailable`，随后 Dashboard 确认 controller `idle`、轮速 `0/0`。
- 已发布并激活 `edge-20261129-045830-fa27703-fc435986`；Gateway、Qwen 后台均为 `ready`，
  上一版 `edge-20261128-175014-fa27703-3f92e620` 保留可回滚。

### 厂家 FullPlan 前半球开发适配

- 结合厂家 OpenAPI、实机 FullPlan 配置、二进制字段字符串和已有单人保存帧，冻结开发范围的
  polar 契约：角度 degree、距离 metre、左正右负；该证据只启用单人前半球开发门，不改写严格
  `approach-calibration.json` 的未验证状态。
- `/api/approach/start` 先运行当前讲话的无底盘预锁；只有唯一人员、LiDAR、头姿和厂家 polar
  同时一致才调用现有 `/start_to_audio_track`，不新增自研底盘控制器。
- FullPlan 运行中沿用人员 track/epoch 锁、厂家 polar 几何核对、Action、轮速、里程、时长和
  外部距离监测；目标失配、丢失、取消或异常时原生 stop 与独立 `MOTION_STOP` 并行执行。
- 厂家配置的 `0.30 m/s` 只标为 `vendor_config_time_upper_bound`；状态显示开发上界可用，但
  `travel_limit_fallback_verified=false`，不冒充物理实测。
- Dashboard 全量回归 `353 passed, 8 skipped, 31 subtests passed`；机器人端三份改动文件与
  工作区哈希一致。部署前备份位于
  `/userdata/developer/dashboard/backups/before-v2-fullplan-20261129-132304/`，新 PID `25752`。
- 机器人当时处于充电且未装车，start 冒烟稳定返回
  `charging_or_charger_state_unverified`/`not_on_vehicle`；FullPlan 未启动，`in_audio_track=0`，
  双轮速度 `0/0`。
- 当前仍未完成前左/正前/前右预锁与靠近实测，因此二元结论继续为“有问题”，Agent 工具也继续
  停在无底盘预锁入口。

证据：[FullPlan polar 契约与开发适配](../../../artifacts/vendor-fullplan-polar-contract-20261129/report.md)

### Agent 全链入口、讲话绑定修复与精简交互

- 从 13:54 左侧实测日志复现到 `ambiguous_utterance_audio`：旧关联使用 3 秒 pre-roll，机器人上一句
  TTS 尾声和用户本轮“到我这边来”同时成为候选。现改为 speaker 片段必须与目标 turn 在同一
  receive-time 时钟上真实重叠；跨两个 turn 的合并片段仍 fail closed。
- 接入厂家 `/start_to_control_head` HeadOnly action，新增最长 6 秒的单次搜索；等待 Agent 播报和
  0.8 秒回声尾后再启动，只停止本请求拥有的精确 goal。机器人端无人冒烟得到 feedback `6`，
  stop 确认，搜索前后没有底盘命令，HeadOnly 未遗留所有权。
- `/api/approach/start` 在装车离桩时先执行 HeadOnly，再进入既有唯一人物、LiDAR 和厂家 polar
  一致性门，门通过后才提交 FullPlan。HeadOnly 在 base-control lock 外运行，搜索期间收到 Stop
  会改变 epoch，随后 FullPlan 启动被拒绝；充电/未装车时不产生转头副作用。
- `m1_approach_caller` 已从无底盘预锁入口切到完整 `/api/approach/start` 与既有 lifecycle。
  Dashboard 继续保留完整诊断，但实时模型只收到 `searching / moving / arrived / not_found`、
  是否开始/到达和必要的可操作原因；生命周期通知也不再注入传感器、track、规划器、内部状态名
  或任务 ID。
- Dashboard 全量回归 `366 passed, 8 skipped`；端侧定向测试 `11/11`。Dashboard 发布 PID `25172`；
  Agent 激活 `edge-20261129-064137-fa27703-3789f563`，manifest 373 文件校验通过。无上下文部署
  冒烟返回精简 `not_found/current_call_unavailable`，没有调用 Dashboard 或运动。
- 前一候选 release 的首个 worker 在部署会话收尾时收到 SIGTERM；最终 release 的首个 worker
  也因 Gateway/backend 启动就绪跨过监督窗口而被常驻 supervisor 重启。恢复后的 PID `8321`、
  supervisor `healthy`、Gateway 与 Qwen backend 均为 ready，部署冒烟随后通过。机器人仍在充电桩
  上，尚未做本版本 FullPlan 物理运动；下一步只需一次前左自然呼叫来区分目标入口与规划执行结果。

设计说明：[前半球呼叫者预锁 V2（历史设计）](../../history/caller-prelock-v2-2026-11-30.md)

### 前左首次全链实测诊断与入口修复

- 用户从机器人前左完成自然呼叫。speaker 时间窗成功唯一绑定到当前 Agent turn，证明上一轮 TTS
  pre-roll 歧义修复有效。
- 厂家 HeadOnly 在约 `5.77 s` 内返回 feedback `5`、确认看到人并正常 stop；头部搜索与厂家人员
  入口可用，底盘没有启动。
- Gateway 的 Client Action 默认 5 秒先于 HeadOnly 完成，Agent 收到 `client_action_timeout`；后台
  Dashboard 随后继续到预锁，并因短指令内有效自研 DOA 少于两帧返回
  `utterance_sound_measurements_insufficient`。
- 将 Client Action 默认时限扩为 20 秒；将本地刚执行、看到人、正常 stop 且有单调时间锚点的
  HeadOnly 结果作为单人开发粗方向后备。真正目标仍必须由后续唯一视觉人员、LiDAR 距离和厂家
  polar 几何一致性锁定，未把头向直接用于底盘运动。
- Dashboard 全量回归 `360 passed, 8 skipped, 35 subtests passed`；Agent 端测试 `12/12`。
  Dashboard 新 PID `17527`，备份位于
  `/userdata/developer/dashboard/backups/before-head-fallback-20261129-1525/`；Agent 激活
  `edge-20261129-072545-fa27703-33e3de2b`，Gateway、Qwen backend 和唤醒 worker 均恢复 ready/waiting。
- 当前仍没有 FullPlan 启动或靠近成功证据；下一步是同一前左站位复测，不需要补采音频。

### 前左第二次全链实测与瞬时 LiDAR 修复

- 本轮讲话再次唯一绑定到当前指令；厂家 HeadOnly 在约 `6.39 s` 内返回 feedback `5`、确认看到人并
  正常停止。底盘未移动，FullPlan 未启动。
- Dashboard operation `b13798e01d5d4fa78b1067d05c558538` 在预锁瞬间因 `lidar_stale` 终止；
  终止后扫描已自行恢复为新鲜数据，证明这是瞬时采集缺口，不是持续离线。
- 控制器现对 acquisition 阶段的 `lidar_stale/scan_unavailable` 保持静止并在 8 秒内重试；只对这两种
  暂态原因重试，其余目标或安全失败仍立即关闭，超过期限仍以原原因失败。
- 同时定位到发布包 `main.mjs` 没有向 `ApproachLifecycle` 注入 Gateway client-event publisher，导致
  后台终止后 Agent 没有主动反馈。发布同步现应用仓库版本化补丁，并在 release 校验中强制检查
  publisher 与 shutdown 清理接线，避免再次被上游同步覆盖。
- Dashboard 全量回归 `362 passed, 8 skipped, 35 subtests passed`；新 PID `12090`，备份位于
  `/userdata/developer/dashboard/backups/before-lidar-retry-20261129-1550/`。Agent 激活
  `edge-20261129-075132-fa27703-af75b65a`，Gateway、Qwen backend、speaker identity 和唤醒 worker
  均为 ready/waiting；控制器 `idle`、双轮速度 `0/0`。
- 新 Target 仍是“有问题”：尚无前左 FullPlan 启动、真实靠近和到达停止证据。下一步仍是同一站位
  自然呼叫一次，不补采音频。

### 前左第三次全链实测、异步感知配对与唤醒时延修复

- operation `a4ffa5ca41c84716893b38db7f2a3146` 在 HeadOnly 后没有启动 FullPlan：第一次预锁得到
  `lidar_stale`，有界重试后得到 `sensor_time_mismatch`；全程双轮保持停止。
- 根因不是视觉或 LiDAR 持续离线，而是串行 HTTP snapshot 中“同一 record”被错误当作同步采样；同时
  预锁重复深拷贝完整 30 秒 LiDAR history，两个尝试分别耗时约 4.8 秒和 3.8 秒。
- 感知层现只复制最近窗口，按真实采集时间跨 record 选择视觉—LiDAR 同步对，保留更早同步 scan 做
  范围时序核对；`sensor_time_mismatch/range_history_unavailable` 加入原有 8 秒静止重试集合，未降低
  `max_skew` 或时间不确定度门。
- 唤醒日志显示 KWS 及时命中，但冷建 Realtime 约 `830 ms`，唤醒词被送入模型后直到约 5 秒才开始
  播报，用户后续命令与播报重叠。待机现在预热 provider；检测前的关键词缓存不再送给模型，检测后的
  命令音频继续缓存到 `voice.ready`。
- Dashboard 全量回归 `365 passed, 8 skipped, 37 subtests passed`；唤醒/Realtime 定向回归
  `59/59`。Dashboard PID `13532`，备份位于
  `/userdata/developer/dashboard/backups/20261129-approach-sync-fix/`；Agent 激活
  `edge-20261129-082437-fa27703-29859ff2`。最终 Agent online、Gateway/Qwen ready、wake_word waiting。
- V2 仍为“有问题”：修复已部署，但尚未取得前左 FullPlan 启动、靠近和到达停止的复测证据。

### 前左复测：同句命令保留与相邻讲话片段合并

- 本轮 local-ASR 于 `08:33:37.922Z` 检测到唤醒，但旧逻辑清除了完整 6 秒环形缓存；由于 local-ASR
  在整句结束后才返回，“你好M1”之后同一句里的命令也被一并丢弃。Realtime 已在待机期预热，
  因而本轮不是 provider 冷连接问题。
- 后续 `voice-1795941255316-3` 正确转写为“到我这边来”并调用 `m1_approach_caller`，但工具在
  214 ms 内返回、Dashboard 保持 `idle`。对应讲话被 speaker VAD 切成
  `speaker-402b92b04256-791/792` 两个相邻片段，旧规则把多个片段直接判为
  `ambiguous_utterance_audio`。
- local-ASR worker 现在从识别文本估算关键词后的命令后缀；仅关键词仍重放 0 ms，含同句命令时只
  保留该后缀及推理期间的对应缓存。快速 KWS 仍完全丢弃关键词，不把“你好M1”作为对话轮。
- 当前讲话绑定允许合并同一音频流、唯一指向当前 turn、间隔不超过 500 ms 的相邻片段；跨 turn、
  跨音频流、长间隔、缺失采集时序或 discontinuity 仍失败关闭。保存的本轮真实记录离线重放已返回
  `ready`，合并序列为 `2299194–2299320`。
- Agent 端定向测试 `15/15`；Dashboard 感知定向测试 `38 passed, 4 subtests passed`；发布校验覆盖
  373 个文件。最终激活 release `edge-20261129-085737-fa27703-c0e1a49b`，Agent online、Gateway 与
  Qwen backend ready、wake_word waiting，Dashboard controller idle。
- V2 结论仍为“有问题”：代码故障已修复，但还需要一次前左真人自然呼叫证明工具实际进入
  HeadOnly/预锁/FullPlan，并取得靠近与停止结果。

### 前左复测进入预锁：修复延迟到达的同步 LiDAR scan

- 当前讲话 `voice-1795943119634-4` 唯一绑定到
  `speaker-402b92b04256-928`，`m1_approach_caller` 成功建立 Dashboard operation
  `a557749104d047adbadb8c1526b54c47`；这证明上一轮的同句命令和 speaker 片段修复已越过 Agent
  工具入口。
- operation 到达 HeadOnly 后预锁，在 8 秒 acquisition 窗内执行 11 次静止重试，结果在
  `lidar_stale` 与 `sensor_time_mismatch` 间切换，最终 blocked。FullPlan 未启动，记录的
  `distance_travelled_m=0`、`travel_upper_bound_m=0`。
- 在线连续采样显示 LiDAR source capture 比 ROS receipt 早约 `0.22–0.30 s`。同步某一视觉帧的 scan
  往往已在物理上完成采集，但直到稍后的 HTTP poll record 才能被读取；旧跨-record 实现只查看
  receipt 不晚于视觉 record 的 scan，因此仍系统性差一拍。
- 配对现在遍历完整最近窗口，允许使用稍后收到但 `stamp_mono` 不晚于目标视觉 record
  `collected_mono` 的 scan；采集时刻真正位于未来的 scan 仍被拒绝。`max_skew`、新鲜度、80 ms
  开发不确定度与历史 scan 要求均未放宽。
- 新增“延迟 receipt 的同步 scan 可用于预锁”和“未来 capture 禁止借用”回归；Dashboard 全量测试
  `367 passed, 8 skipped, 37 subtests passed`。部署文件 SHA-256
  `ef4c009a91e190612706d1c8e458792308a08acccbc0716b652cc06825d7950a`，备份位于
  `/userdata/developer/dashboard/backups/before-future-scan-pair-20261129T171257/`，新 PID `32106`。
- Dashboard、ROS、Audio Service、Vision Service 与感知轮询均已恢复，控制器为 `idle`。V2 仍为
  “有问题”，下一步仍需一次前左自然呼叫验证唯一人物/polar 预锁、FullPlan 启动与到达停止。

### 前左再次预锁失败：统一开发时钟估计器

- operation `7b014ce1bdc6473193ad7b906797627e` 绑定讲话
  `voice-1795943843765-7` 后再次到达 HeadOnly 后预锁；8 秒内重试 10 次，原因在
  `lidar_stale/sensor_time_mismatch` 间切换，最终 blocked。FullPlan 未启动，左右轮停止，记录位移
  与上界均为 0。
- 先前“读取稍后 receipt record 中已完成采集的 scan”修复没有消除问题，因为归一化仍把视觉
  `received_monotonic` 与 LiDAR 未标定的 header `captured_mono` 比较。在线样本的 header-to-receipt
  差约 `0.22–0.32 s`，这不是目标运动，也不是随机网络抖动。
- 单人开发门现统一使用同机 monotonic receipt-time，并保留每路 80 ms 不确定度；严格产品路径仍使用
  独立验证的 capture-time，不受该开发例外影响。25 组在线快照中找到 11 个低于 90 ms 的
  vision/LiDAR receipt 对，最佳差值 `21.7 ms`。
- 当前 scan 仍必须与视觉满足原 `max_skew`。历史 scan 只用于静止目标的短时距离一致性，现在要求
  新鲜、早于当前 scan 且头姿窗口稳定，不再要求两帧 scan 都与同一视觉帧重叠。否则实际约 4 Hz 的
  poll history 无法把两帧 LiDAR 同时放入剩余不足 100 ms 的视觉同步预算。
- 新增共同 receipt estimator、延迟 receipt、未来 capture 禁止借用及 post-aim 历史 scan 回归；
  Dashboard 全量测试 `369 passed, 8 skipped, 37 subtests passed`。最终部署哈希：
  `approach_perception.py=685a7f574e2b4b9251e101f5317cc451bfeaf61fa3fcfc55da6f6599c9baf870`、
  `person_fusion.py=ff20079532e4e470025dade8166c15de150633cbec6d2b1fc971b1c1aa472b11`；
  备份 `/userdata/developer/dashboard/backups/before-receipt-fusion-20261129T172928/`，新 PID `16601`。
- V2 仍为“有问题”：修复已发布，下一步需前左复测确认预锁和 FullPlan，不把本次代码回归冒充实机成功。

### 完整软件链回放、发布闸门与运行版本核验（晚间）

- 复用两次已保存的真实讲话时间记录，新增可复用 `replay-approach-chain.mjs` 和 Python JSONL
  bridge。链路经过实际工具、HTTP 客户端、FastAPI、生产标定/profile、视觉/LiDAR 融合、控制器和
  lifecycle；只模拟原始传感器输入、HeadOnly/FullPlan 与车辆反馈，不录音、不放音、不启动实机动作。
- 实际组装包回放 8 项通过：两次真实绑定、注入重启孤儿 turn，以及正向、目标丢失、HeadOnly 未见人、
  新鲜 receipt 的头姿覆盖延后、覆盖延后后目标丢失。Python 另验证左/中/右模拟几何与最新 polar 变化。
  这些是软件集成证据，不能证明真人唤醒率、真实规划或物理到达。
- 修复过期未闭合 Gateway turn 污染新命令的问题。现有真人记录没有这种孤儿 turn，故这是回放发现
  的潜在缺陷，不追加为最近现场失败的已证实原因。
- 回放发现视觉/LiDAR receipt 接近当前时刻时，±80 ms 窗口会要求尚未来到的头姿反馈。预锁现在用
  当前时刻评估，使用已经收到的后续头姿覆盖较早帧；运行中仅对此暂态择取先前完整帧，最新人物、
  epoch、厂家 polar 仍必须一致。未覆盖窗口进入原有有界静止重试，不放宽时间差与稳定门。
- 新读取的 18:33 operation `8b7e0edf2f9640b79268d3ca1329421f` 已通过讲话绑定，但 HeadOnly
  feedback `6`、未看到人（6.46 秒），且短指令无足够自研 DOA，最终 blocked；FullPlan 未启动。
  控制器现保存每次 `head_search`、`call_event_id` 和 `prelock_diagnostics`，对话仍只接收简短结果。
- 停止距离改为 Dashboard 单一配置，当前维持 1.2±0.2 米执行带。只读 ROS 参数复核确认厂家
  `follow_distance_=0.8`、`stop_hold_distance_threshold_=1.35`、`enable_head_buffer_stop_=true`、
  `head_buffer_stop_thresh_=70`；项目 0.8±0.2 米目标尚未满足，后续需调整厂家有效停止合同。
- 发布校验增加实际 native wake 配置解析、依赖/配置清单及 Gateway observe/reset 接线；对配置回退、
  reset 缺失、sherpa 缺失、ASR 配置未入清单四种故障均拒绝。`sync-edge.ps1` 在部署前强制完整回放。
- Dashboard 全量 `379 passed, 8 skipped, 40 subtests passed`；Agent 定向 `18/18`。发布
  `edge-20261129-110034-fa27703-a0fc5af7`，Dashboard PID `8616`；重启后麦克风、Gateway、backend、
  speaker 服务和唤醒 waiting 均恢复。60 秒在线只读检查记录 119 个不同雷达序列，HTTP 无错误，
  仅通过开发用检查，不激活严格标定 profile。
- 运行版本审计额外发现 `recent_observation.py` 未部署，缺失原始 analysis window、观测 ID 和时间戳；
  已确认线上 `localization/service.py` 与本地一致，并仅补发缓存模块。现网 DSP 保留现有版本与算法，
  不为消除哈希差异切换实验几何 SRP。音频缓存/service 定向测试通过。
- 已同步根 README、工程/现场 TODO、架构、部署说明与厂家契约报告。当前无新增用户采样 TODO。
  V2 仍为“有问题”：剩余厂家停止合同、未见人时有限搜索，以及真实左/中/右接近与停止验收。

## 晚间：有限补扫、厂家停止参数与俯仰修正

- 沿用厂家HeadOnly，未见人时停止自有goal，再经厂家高层 `/ControlHeadMotion_topic` 做有限补扫。
  总预算15秒；新鲜唯一人物、稳定头姿后才进入视觉/LiDAR/polar预锁。保留厂家原feedback，不伪造看到人；
  Stop、goal变更和播放恢复后不追加动作。借用会话不被误停，失败在预算内归中。
- HeadOnly/补扫结果加入任务内部诊断；补扫方位复用现有视觉标定与实测yaw，并保持track/epoch一致。
  增加补扫正向和换人拒绝完整回放；对话只接收必要结果，HTTP/Client Action预算为23/28秒。
- 收尾复核补齐HeadOnly初始Start与Stop的原子提交门、归中提交最多5秒约束；预锁不能用旧匹配帧掩盖最新人物变化。
- 厂家ELF证据表明停止参数在节点构造时加载；新增可复用plan/apply/rollback/verify工具，带原字节备份、
  哈希约束和进程更换核验。StopHold从1.35改为0.8米，关闭70px图像边缘提前停开关，Dashboard目标0.8±0.2米。
- 头部实测暴露俯仰坐标差异：命令0原始反馈约-3.77，标定参考-28.2。当前用户WBC配置方向反转、补偿3.51；
  厂家HeadOnly/FullPlan启动pitch参数直接按整数度×10发高层话题，原-25改为25，保留厂家yaw PID和7°/10°回拉阈值。
- 修复“yaw已到位、俯仰尚未变化”的旧反馈可被早判稳定问题；现在要求预期俯仰后才计稳定时间。
  实测同命令重复反馈超过原0.5°范围，实验室开发容差1°；严格profile仍0.5°，测试证明两者边界独立。
- 复用新脚本检查0/-38/0/+38/0五次头姿，均通过，等待约1.03–1.85秒，最后回中；俯仰反馈-28.20～-28.99°。
  期间暂停语音Agent并恢复，没有底盘动作、录音或放音，没有要求用户配合采样。
- 只重启audio_track_main（2428→11300→31165），保留日志节点；两次修改独立receipt可回滚。六项ROS参数与新PID核验通过。
  这证明重新加载，不等于FullPlan真实运动或0.8米物理停止。
- Dashboard最终全套430 passed、8 skipped、76 subtests；Agent定向19/19；组装包10项链路回放通过。
  发布 `edge-20261129-113529-fa27703-abdc202c`，Dashboard最终PID10250。继续保留旧DSP算法，未为哈希一致切换算法。
- 最终稳定审计三轮服务全部正常；14项文件13项一致，仅DSP为有意保留版本。控制器idle，双轮0/0。
- 更新README、工程/现场TODO、架构、部署说明和本轮证据报告。机器人当前已装车但仍在充电桩；用户下一项仅为移出充电桩。
  V2仍有问题：真实前左/中/右的人员关联、规划接近和停距验收尚未完成。

## 晚间追加：按用户要求改为0.3米停止门槛

- 用户指定停止门槛0.3米。同步Dashboard目标、厂家跟随点与StopHold，软件到达判定带0.25–0.35米；这不是物理停距精度承诺。
  API和可选Agent工具距离下限同步0.3，主语音入口继续从Dashboard读取默认距离。
- 旧0.65米过近判断会阻挡目标，改为0.2米；保守速度乘时间的行程预算由2改为3米，15秒执行期限保持。
  厂家的0.4/1.0米局部候选点半径不代表到人距离，保留；头部pitch25和图像提前停止关闭状态保持。
- 近距离回放改为固定物理宽度的人体前景，暴露旧扫描被更宽人物框覆盖时，两侧背景碎簇被过早计作多个候选的问题。
  融合现在先验证原有前景边界和宽度规则，再要求唯一有效前景；多个有效前景仍拒绝，不按最近距离挑选，未放宽阈值。
- 厂家audio_track_main从PID31165重启为3119，六项参数及新进程验证通过；原字节备份和回滚receipt保存在机器人。
  Dashboard发布为PID9715，备份位于`/userdata/developer/dashboard/backups/before-distance03-20261129`。
- 定向测试108 passed、1 skipped、32 subtests；Agent工具8/8；完整软件链10项通过，发布组装包再次独立通过10项回放。
  Agent激活`edge-20261129-123415-fa27703-0bf83faa`，373文件manifest校验通过，worker PID11567、supervisor恢复healthy。
- 最终三轮线上审计全部健康、状态一致；15个文件14项相同，仅现网DSP按既有决定保留。Controller回读0.3米默认值且合同相容，
  控制器idle、厂家会话inactive、双轮0/0，已装车且未充电。
- 本轮未启动靠近、录音或放音，机器人已移出充电桩。代码、配置和当前技术文档同步；真实0.3米停距与V2左右方向验收仍未完成。

证据：[0.3米变更报告](../../../artifacts/approach-distance03-20261129/report.md)。

## 晚间继续：实机补扫覆盖诊断与已有数据复核

- 在线检查确认0.3米配置仍生效、Agent waiting、当前无可见人员，未出现新版本自然呼叫记录。
  复用无底盘prelock接口做一次空讲话上下文诊断，不伪造呼叫证据、不录音、不放音。
- 实机暴露补扫预算缺口：15秒内只访问−38°和0°，+38°未访问；HeadOnly feedback6，最终归中和控制权释放成功、双轮0/0。
  它证明此前“搜索完成”仍可能漏扫一侧，是本轮新发现，不倒推为之前每次失败的原因。
- 新增可复用`verify-caller-search.py`，默认计划、显式execute才转头；报告区分完成、覆盖、归中和物理停止，
  空utterance应被拒绝绑定，不能把诊断当成关联或到达验收。
- 复核旧音频与联合数据：11个报告依赖、4份dataset、30段保留WAV及排除sidecar哈希匹配；正前/左前联合回放结果完全一致。
  现网指纹四方向6/8有输出，两段正前均无输出；实验fusion的8/8未部署，继续保留厂家搜索后备。
  右侧相机留出可复用，但右侧LiDAR/polar联合和0.3米实机证据仍缺失，未新增用户录音要求。
- 审计脚本新增五路输入时间与坐标报告，只使用机器人时钟；人员结果不由相机头信息替代，未知时延不伪装成已标定。
  架构文档冻结坐标约定，并区分接口定义、配置符号、静态数据证据与仍待实测的范围。
- 搜索修复采用两张连续新鲜空帧提前进入下一点、慢播放查询完成后再计间隔。实机第一次修复后三点均访问，
  但中心短暂头姿失配仍跳点；进一步改为原单点预算内重稳定，不重发动作、不放宽容差，旧视觉证据作废。
- 最终定向74 passed、33 subtests，完整链10项再次通过。Dashboard部署PID5962；最终实机11.26秒在补扫中检测到
  唯一确认人物，保留厂家feedback6，目标视觉帧晚于稳定锚点；因此提前结束搜索，未继续扫完无人三点。
  空讲话上下文仍拒绝呼叫绑定，未启动FullPlan；会话释放、双轮0/0。未把组件通过写成V2靠近成功。
- 初版输入审计的跨SSH采集间隔会抬高sound/vision年龄；已改为一次SSH中在机器人本地读取三路快照，
  保留旧报告并明确其时间限制，避免把工具采集开销误报成相机延迟。
- 最终三轮服务均健康，输入采集无错误；15个文件14项一致，唯一现网DSP差异继续按既定决定保留。
  视觉接收年龄约194ms、scan约71ms、vehicle约36ms；Controller idle、目标0.3米、厂家会话inactive、双轮0/0。

证据：[搜索诊断](../../../artifacts/v2-live-search-20261129/report.md)、[旧数据复核](../../../artifacts/v2-existing-evidence-20261129/report.md)。

## 晚间继续：缩短搜索链路的串行等待

- 用户要求优化链路。上轮11.26秒搜索包含约6.72秒厂家阶段与收尾，不能当作检测器单帧耗时。
  本轮在原有0.8秒安静等待内核验当前视野，合格时不启动HeadOnly；需要厂家搜索时同步看视觉，
  候选出现后停止自有goal，再确认同一人物的新帧与稳定头姿。未找到仍保留有界补扫。
- 新路径继续执行视觉/LiDAR/polar预锁和FullPlan，声学方位可用时也不能丢弃已选track/epoch。
  当前画面路径明确记录未发送头部命令；厂家原feedback保持，不把视觉命中改写成feedback5。
- 每次操作保存视觉证据与quiet/vendor/post-stop-visual/sweep/total耗时，诊断脚本可导出；
  不给普通Agent对话增加阶段播报。
- 178项定向测试、105个subtests通过；Python完整链12项及14个subtests通过，补充日志投影后相关
  2项及8个subtests复跑通过；JS完整链14个场景全部通过。新路径实际运行生产搜索控制器，
  当前画面900毫秒、厂家并行视觉2450毫秒均为虚拟时间，不是实机加速数字。
- 机器人本轮已重启，报告充电、未装车。21:24诊断在发搜索请求前拒绝，未转头、未移动、未录放音。
  厂家新PID2614回读确认0.3米停止参数及pitch25保持。Dashboard四个模块已备份后部署，
  新PID19626，语音Agent重新启动；最终三轮服务全部健康，四个改动模块的SHA-256一致，控制器idle、双轮0/0。
- 同步README、Dashboard/Agent说明、架构、工程与现场TODO。实际提速、三方向靠近及0.3米停距仍待实机证据，
  V2保持“有问题”，不要求新增数据采集。

证据：[搜索链路提速](../../../artifacts/search-latency-20261129/report.md)。

## 夜间装车复测：适配厂家停止后的头姿复位

- 用户装车后，21:42核验装车、离桩、双轮0/0，恢复无底盘诊断。首轮搜索9.995秒通过补扫看到人物。
  第二轮并行视觉命中后，厂家Stop把pitch从标定附近恢复到−4.21°，导致1.5秒复核失败；这是此前模拟遗漏的真实行为。
- 并行路径现等待停止后的新鲜姿态稳定，必要时仅一次高层命令恢复原候选yaw/pitch25，
  再确认同track/epoch的新帧。恢复最多5秒且不突破总15秒，失败不补扫重选人。
  记录`post_stop_correction`和`visual_checks`，不向普通对话逐项播报。
- 186项定向测试、113 subtests通过；Python完整链15项/17 subtests、JS完整链16场景通过。
  新回放模拟Stop复位与延迟姿态反馈，覆盖恢复过程及恢复后换人拒绝。
- 三个模块备份部署后Dashboard PID13435，语音Agent恢复。21:57复测仍走补扫11.931秒；
  21:58并行视觉实机5.664秒成功、无补扫，停止前后都是track457、相同epoch，姿态恢复段1.451秒。
  双轮0/0、控制器idle、所有权已释放；空call仍拒绝，未启动FullPlan。
- 扩展既有水平关联审计脚本，复用生产融合/厂家匹配诊断人物几何，无音频、图像、伪呼叫或运动锁。
  11项测试、13 subtests通过。启动在线诊断时无线连接中断，零联合样本；SSH/ping均超时，
  本机137.1地址仍存在，转发已断开。已请求用户确认电源/网络，几何结果不能判为算法失败。
- 同步技术文档和现场TODO；更正工程TODO中已完成的文档、测试、日志、提交子项，
  将最终实机验收及回滚/重连验证分别保留。V2仍有问题：需要恢复连接、完成三方向实际靠近和停止。

证据：[装车复测](../../../artifacts/search-fastpath-live-20261129/report.md)。

## 22:29 通电后恢复

- 用户确认此前机器人已关机或没电，通电后SSH恢复。Agent重建本机8080转发，Dashboard可访问。
- 三轮音频、定位、视觉、Dashboard和Agent健康检查全部通过；15项文件比对14项一致，唯一差异仍为此前保留的现网DSP。
  最新停止后头姿恢复代码未丢失，厂家0.3米跟随点/StopHold、关闭head-buffer stop、pitch25均回读一致。
- 机器人当前充电、未装车，控制器idle、原生会话未活动、双轮0/0；本轮未转头、未启动底盘、未录放音。
  现场TODO改为充电后离桩装车，再继续人物几何与真实靠近验证，不重复采集。
- 离线复现并修复几何诊断脚本两个边界：接近采样截止不再将正常HTTP超时压缩为几十毫秒，
  最后在途请求可在固定单次上限内完成并记录实际耗时；启用polar回包丢失时清理状态保持未确认，不猜token。
  10项定向测试、13 subtests通过。本轮没有在线启用polar或新增采样。

证据：[恢复核验](../../../artifacts/power-recovery-runtime-20261129/report.md)。

