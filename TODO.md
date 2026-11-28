# M1 主动靠近用户：工程 TODO

## 当前阶段：实验室 MVP（2026-11-29 用户决策）

本阶段只做出一版能在 Agent 交互中体现的“呼叫机器人靠近”：单人站在机器人正前方，对机器人说“过来”“靠近我”或同义表达，Agent 调用专用工具，机器人执行一次明显的、有限时长的向前移动。

当前不把安全性、鲁棒性、多传感器关联、精确定位、距离闭环、路径规划或独立准确率验收作为完成条件。本文后面的 E2E-1 至 E2E-7 保留为后续产品化增强清单，不再阻塞当前 MVP。

### MVP 最短路径

- [x] MVP-0 冻结范围：单人、正前方、实验室、一次有限时长前进；不宣称自主导航或精准到达。
- [x] MVP-1 在 Audio Agent 中增加专用 `m1_approach_caller` 工具，并把“过来/靠近我/到我这里来”明确绑定到该工具。
- [x] MVP-2 本地验证工具枚举、意图提示和 Dashboard 有限时长运动调用。
- [x] MVP-3 发布 Agent 到 `192.168.137.169`，确认服务恢复且工具可枚举。
- [x] MVP-4 实机演示一次：用户位于机器人正前方，通过 Agent 说“过来”，机器人产生明显向前位移并自动停止。

当前二元结论：**没问题**。当前实验室 MVP 已完成一次真实端到端成功：2026-11-29 02:08:48 唤醒，02:09:15 Agent 调用专用 `m1_approach_caller`，02:09:17 Dashboard 下发 1.5 秒 `MOVE_FORWARD`，02:09:19 自动 `MOTION_STOP`；用户现场确认机器人产生了明显靠近位移。随后 02:09:33 的 `MOVE_BACKWARD` 是用户要求“回去”触发的独立动作，同样在 1.5 秒后自动停止，不属于靠近链路失败。测试后机器人保持 `is_on_car=1`、未充电、步态停止且左右轮速为 0。

Dashboard 当前没有从厂家轮速/里程遥测中独立确认这两段位移，运动审计仍标记 `observation_result=not_confirmed`；该缺口列为后续可观测性增强，不反向否定当前只要求“Agent 交互中能完成一次靠近”的 MVP。成功证据由 Agent 工具日志、Dashboard 命令/自动停止审计和用户现场确认共同构成。

已发布 `edge-20261128-175014-fa27703-3f92e620`：`m1_approach_caller` 在下发移动前强制确认 `is_on_car=1`；未装车时返回 `robot_not_mounted` 且 `executed=false`。恢复底座识别后，上述真人演示通过，证明该失败关闭门不会阻断有效装车状态下的靠近动作。

当前阶段已按约定结论收敛为“没问题”。声源方向、视觉关联、LiDAR、避障、精确停止和多场景鲁棒性均为后续增强，不作为反向否定 MVP 的理由。

---

以下为 2026-11-29 之前按产品化标准整理的工程清单，现作为后续增强保留。

更新于：2026-11-29 00:18（Asia/Shanghai）

## Target 与完成定义

**Target：用户叫一声机器人，机器人能主动靠近用户。**

完成不是“声源角度看起来正确”，而是机器人在受控安全条件下完成这条闭环：

1. 收到一次真实用户呼叫，并形成唯一的呼叫事件；
2. 在多人或多个视觉候选中关联到正确的呼叫者；
3. 获得可用于规划的目标位置和障碍信息；
4. 安全开始移动，持续更新目标，接近到约定距离后停止；
5. 歧义、传感器过期、目标丢失、未装车、充电或急停时拒绝移动或安全停止。

声源定位、讲话事件、视觉人员、2D LiDAR、目标关联、路径规划和轮式运动都是该闭环的子能力。声源方向只负责缩小人员候选范围，不单独承担身份、精确距离或导航。

## 当前结论

**有问题：端到端 Target 目前不能运行。**

机器人无线连接与 Dashboard 已恢复。候选 profile 现在除了六项未验证的感知/时序映射门外，还通过独立的显式门要求 `deployable=true` 且 `motion_allowed=true`；当前 profile 两项均为 `false`，即使未来误填了其他标定字段也不能启动 FullPlan。实机部署后 `motion_authorized=false`、控制器 `idle`、双轮速度为 0。Dashboard 启动脚本也已修复“孤儿旧进程冒充新进程健康”的问题，健康响应现在携带并核对实际 PID。

2026-11-28 的实机核验表明，呼叫链、音频和视觉服务可运行。此前报告的视觉约 3.5 秒延迟已被证伪：当前最近 100 个精确锚点的采集到检测结果延迟为 `79.0–206.4 ms`，中位数 `92.6 ms`。已从水平角与两段人物—LiDAR 证据生成并部署 motion-disabled 候选 profile；实机成功加载，静态几何字段完整，但预检按设计被视觉、LiDAR、声音、讲话事件时序及厂家目标映射六项阻断。无线连接现已恢复，不依赖 USB；Dashboard 本轮最终实际监听 PID 为 `9065`。控制器 `idle`、轮速为 0，FullPlan 未启动。外部手机三轮双路音频已完成：两轮通过冻结质量门，第三轮无丢帧且四通道峰位置一致，但峰强度略低于门限；可得到处理后讲话流相对原始阵列晚 `297.3 ms`、开发用保守界 `±50 ms`，严格数据集门仍为 `2/3` 未通过。该证据只解决音频链间相对对齐，不能证明音频—视觉/LiDAR 绝对对时，也不写入可激活 profile。自有几何路线只读审计已经部署，当前准确拒绝运动，尚缺运动轴、车体包络、行程观测、障碍余量、独立停止、呼叫者目标以及装车/充电状态等验证。

| 环节 | 当前状态 | 实机证据 | 结论 |
| --- | --- | --- | --- |
| 呼叫与 Agent | 部分可用 | Audio Agent `online`；Gateway/输入/输出均 `ready`；唤醒词为“你好M1”，状态 `waiting` | 在线不等于已通过端到端呼叫验收 |
| 讲话事件时间线 | 可用 | 8093 为 `timing_only`；采集在线；最近事件 `audio_timing_available=true` | 可把一次讲话绑定到时间窗，但当前不做说话人身份推理 |
| 粗声源方向 | 开发能力可用，未验收 | 8095 健康且有生产模型；`accuracy_verified=false`；新融合候选未部署 | 只能作为候选筛选线索，不能直接驱动运动 |
| 视觉人员 | 新鲜结果可用，采集时间仅稀疏锚点可证明 | 检测与跟踪约 9.8 Hz；厂商日志每 100 帧记录一次内部计数与相机 `notify_seq` 的精确对应；最近 100 个精确锚点延迟为 `79.0–206.4 ms`、中位数 `92.6 ms` | 旧 3.5 秒结论已纠正；非锚点帧仍不得伪装为精确采集时间，单次运行统计不能作为跨重启安全上界 |
| 音频—视觉—LiDAR 关联 | 静态几何已部署，完整 profile 仍阻塞 | 两段无音频会话经用户确认物理左侧并修正符号后，视觉/LiDAR 最大方位差 `0.20°`、`0.91°`，唯一簇比例 `6/7`、`7/8`；候选 `approach-calibration.json` 已部署且 `profile_error=null` | 候选明确 `deployable=false`、`motion_allowed=false`；预检继续拒绝未验证时序和厂家目标映射 |
| 轮式空间观测 | 部分恢复 | 装车后 LiDAR 再次停止发布；调用 `/lidar_enable` 后恢复为约 0.2 秒新鲜度、每帧约 444–445 个有效点；导航生命周期仍 `inactive`，map/pose/map transform 不可用 | LiDAR 链本身可用，但固件状态切换后需显式恢复；仍需核实 FullPlan 行程反馈 |
| 轮式硬件状态 | 当前不满足运动门槛 | 重启后业务参数报告 `is_on_car=0`、`is_charging=1`；左右轮速为 0、控制器 `idle` | 当前无需用户处理；只有静态链路与 profile 通过、准备进入受限运动验收时才恢复物理门槛 |
| FullPlan 接口 | 仅接口就绪 | 原生会话 `ready=true`，但不支持显式 target id/ROI，目标锁定未验证 | 尚未完成受限运动与停止验收 |
| 自有几何路线 | 只读审计已部署 | `/api/approach/route-audit` 永远不下发命令；实机 `dry_run_ready=false`、`movement_authorized=false` | 安全门可解释地失败关闭，尚不能运动 |
| 端到端 | 未完成 | 没有“呼叫→正确目标→移动→停止”的独立成功记录 | Target 未达成 |

说明：视觉相较 11 月 26 日的 `degraded` 已恢复。旧实现把检测内部回调计数和相机通知序号按数值相等绑定，制造了约 3.5 秒的假延迟；现已改成只接受厂商 `img_sub.log` 证明的精确映射，并把检测订阅改为 best-effort 最新状态，避免服务重连后回放积压结果。LiDAR 旧缓存过期的根因是传感器未启用，调用 `/lidar_enable` 后已恢复，关闭方式为 `/lidar_disable`。Windows 到 `192.168.137.169` 的路由经 Wi-Fi Direct 虚拟适配器，不依赖 USB。

厂家 OpenAPI v0.3 提供云端跟随、基础移动和地图导航接口，但请求需要 AK、签名、设备 SN 等公共 Header；它不是 `192.168.137.169` 上的本地接口。更关键的是，`follow/start` 的 `ID` 被明确标注为“目前不做处理，仅占位”，所以该接口不能证明厂商跟随目标就是本次呼叫者；只能在完成独立呼叫者关联后作为待验收的运动执行候选。

## 当前关键路径

任务严格按下列顺序推进。前一门槛未通过，不启动后续真实运动。

### [x] E2E-0 对齐产品 Target 并重做实机基线

负责人：Agent

- 已将项目判断标准改为“用户呼叫后主动靠近正确用户”。
- 已核验机器人 `192.168.137.169` 的 Audio、Audio Input、定位、Vision、Dashboard、Agent、融合预检与运动状态。
- 已把原 860 行的模块型清单归档到 [`TODO_HISTORY_20261128.md`](TODO_HISTORY_20261128.md)。

完成证据：本文件的状态表；本轮只读检查未发起录音、头部或底盘动作。

### [ ] E2E-1 建立一次呼叫的统一事件与静态目标候选

负责人：Agent；当前可直接做，无需现场操作。

- 定义统一 `call_event_id`，把唤醒/用户轮次、讲话起止序列、粗声源方向和同时间窗视觉轨迹串到一条可审计记录。
- 复用现有 `speaker_turn_id`、capture sequence 和 `recent_observation`；不重新制造另一套时间轴。
- 单人场景应给出唯一人员候选；多人、无新鲜方向、无新鲜视觉或证据冲突时必须返回 `needs_target`，不得猜最近的人。
- 先只输出“选中了谁、为什么、证据多新”，不移动机器人。

当前进度：已实现并部署稳定 `call_event_id`、只读 `POST /api/approach/resolve` 和显式呼叫绑定的 `POST /api/approach/route-audit`；后者要求 `call_event_id`、讲话绑定和目标锁属于同一轮。旧 GET 只保留最近快照诊断，因没有显式 `call_event_id` 永远不能成为 ready 路线。负向实机 smoke 返回 `needs_target`/`call_event_binding_unverified`，且 `movement_requested=false`、`movement_started=false`。已纠正视觉序号域误绑定：只有厂商日志明确记录的内部计数/相机序号锚点才传递采集时间，其余帧失败关闭；服务重连后的旧结果回放也已消除。Vision Service 现保存最近 100 个精确锚点的延迟统计；本轮只读审计为 `79.0–206.4 ms`、中位数 `92.6 ms`，但尚未冻结为跨重启独立安全上界。当前因非锚点帧尚无已验收的接收延迟上界且 profile 缺失，正向唯一目标尚未通过。

2026-11-29 又对三份轮转厂家日志执行跨 epoch 审计：2578 个锚点覆盖 5 个 epoch，固定偏移曾为 `+34`、`+82`，最新 epoch 内也出现 `+76/+78/+79` 和 2 次相邻间隔不一致。当前尾部虽连续 756 个锚点为 `+79`，仍不能安全推广到非锚点。已增加可复用审计脚本和运行时诊断，明确保持 `extrapolation_authorized=false`。

新增安全门：`ApproachPerception.status()` 明确输出 `deployable`、`motion_allowed` 和二者合取的 `motion_authorized`；`ApproachController.start()` 在任何原生感知准备或 FullPlan 请求之前拒绝 `motion_authorized!=true`。相关方法测试为 `78 passed`（另含 13 个 subtests），实机只读 smoke 保持 `movement_requested=false`、`movement_started=false`。

完成门槛：对保存的事件或在线只读事件可重复得到同一关联结果；歧义样本稳定拒绝；记录中不混用接收时间和采集时间。

### [ ] E2E-2 恢复可规划的空间观测

负责人：Agent 先诊断；只有确认必须改变物理状态时才转入 `FIELD_TODO.md`。

- [x] 查明 LiDAR scan 停在约 19 小时前的原因：传感器处于 disabled；调用 `/lidar_enable` 后已恢复新鲜数据。
- [x] 验证装车/离充电后的静态硬件状态：`is_on_car=1`、未充电、轮速为 0；LiDAR 经 `/lidar_enable` 恢复新帧。
- [x] 修复 LiDAR 无效射线分类丢失：有限命中、正无穷无回波与 NaN/越界未知射线现在分别保留计数和索引；`positive_infinity_semantics_verified=false`，不会把无回波自动声明为空闲。部署后实机一帧为 449 个有限命中、0 个正无穷、1 个未知射线，证明旧 `None` 不能统一解释为净空。
- [x] 修复行程上界的证据门：厂家 `maxSpeed_=0.30 m/s` 只是配置上限，不再被当作已实测速度上界。只有带版本化 `verified=true`、`evidence_id` 的独立速度证据才允许“速度 × 时间”回退；当前实机明确返回 `travel_limit_fallback_verified=false`，因此没有新鲜里程计时严格拒绝启动。
- [ ] 验证所选 FullPlan 路线的行程观测。
- 冻结首个闭环的运动路线：优先复用厂商原生 FullPlan；只有改用 map-frame 导航时，才把 map、pose 和 map transform 列为强制输入。
- 对 FullPlan 路线核实新鲜 scan、车辆反馈以及“新鲜里程计”或“已验证速度上界 + 时间上界”之一；不能用“存在 publisher”代替新鲜度验证。
- 核实所选路线的坐标系、单位、正负方向、行程上界和停止反馈。
- 保持运动门关闭，诊断阶段不发送底盘目标。

完成门槛：预检连续返回新鲜 scan 和车辆反馈，并具备可审计的行程上界；若选择 map-frame 路线，再额外要求新鲜 pose/map/transform。任一所选输入陈旧或缺失时自动阻断。

### [ ] E2E-3 生成最小可用的目标关联标定 profile

负责人：Agent 负责工具、采样控制、分析与部署；用户只负责 Agent 明确列出的现场摆位或机器人装车。

- 复用现有联合采样器和离线分析器，优先标定 Target 必需的相机、LiDAR、麦克风/机身坐标和物理时间偏差。
- [x] 二进制审计已证明厂商将完整 `640×640` NV12 直接 resize 到 `960×544` 模型平面，无 crop/padding；检测框到方形 NV12 的仿射已确定。
- [x] 已复用 2026-11-15 静态点位建立经验水平角映射：三个开发点拟合后，两个独立左右留出点误差约 `0.05°`、`1.36°`；不再为此重复采集。冲突的 `front_holdout` 标签已排除。
- [x] 已把旧点位拟合固化为可重建的 `m1-horizontal-bearing-profile/v1` 组件；新增工具明确标记 `component_verified=true`、`deployable_as_complete_approach_profile=false`。
- [x] 已对当前实机执行 12 次只读检查：LiDAR 序号持续增长、头部姿态在组件范围内，但没有检测到可见人物；未启动录音或动作。
- [x] 完成两段无音频人物—LiDAR 已知位置验证。用户确认第二段为机器人自身左前方；视觉与 LiDAR 横向符号统一乘以 `-1` 后，跨传感器和外部方向门均通过，静态范围组件 `range_component_verified=true`。
- [x] 本地融合层已增加 `empirical_horizontal_bearing_lidar_2d` 路径，以经验人物角域直接筛选 2D LiDAR 前景簇；保留簇歧义、边界深度跳变、宽度、历史连续性和不确定度门。
- [x] 已增加可重建的 motion-disabled profile 生成器并部署候选配置。相关 46 个测试通过（1 个环境依赖测试跳过）；实机 profile 成功加载，`profile_error=null`，控制器保持 `idle`，双轮速度为 0。部署前文件已备份到机器人 `/userdata/developer/dashboard/backups/20261128T2015-candidate/`。
- [x] 已增加可复用的双路音频时序采集/分析工具；无需用户说话即可同时保存六通道原始阵列与处理后单声道。采集器已修复同步 HTTP 轮询拖慢 WebSocket 的问题，并记录服务端单调时钟锚点、外部设备、摆位和信号 ID。新增由用户主动执行的 `run-external-audio-timing-collection.py` 包装器：它等待机器人脚本返回 `ready=true` 后才提示播放，自动下载会话并失败关闭分析。机器人自扬声器样本只用于回声链诊断；当前电脑扬声器产生的三段记录按用户约束作废，均不得进入验收。
- [x] 生成确定性的 10 秒外部宽带时序信号 `external-broadband-chirp-v1:9b2cc981bfc3e568` 及可复现生成器。外部时序包装器已收敛回既有交互式采集框架：直接复用 `SessionLog` 和统一提示组件，单命令管理三轮，录音前确认摆位，录后支持确认、重采、返回、草稿退出与 `--resume` 续采；未确认尝试保留但不进入统计。
- [x] 完成外部手机三轮时序采集并新增跨轮汇总分析器。三轮无断流、无丢帧；偏差为 `303.4/271.4/297.3 ms`，跨度 `32.0 ms`。冻结质量门通过 `2/3`，第三轮四通道相关峰位置只差 `8 ms`，但 robust-z `7.01–7.59` 低于预设 `8.0`，因此没有事后改判。现可使用 `297.3 ms ±50 ms` 的开发相对校正，`relative_timing_verified=false`、`absolute_audio_capture_timing_verified=false`、`profile_activation_allowed=false`。
- [x] 已完成一次 20 秒只读运行时审计：57 个唯一 LiDAR 帧的 ROS header 到 Dashboard 回调延迟为 `194.8–310.3 ms`、中位数 `255.4 ms`；视觉精确锚点为 100 个。开发质量门通过且无 HTTP 错误，但该证据不能证明 LiDAR 驱动发布前延迟或跨重启最坏值，因此明确保持 `passed_for_profile_activation=false`。
- [x] 修复实时轮询复制整段相机帧头历史的问题：`/api/approach/sensors` 默认响应由约 `210 KB` 降至约 `14 KB`，只读审计由 20 秒仅 13 个唯一 LiDAR 帧恢复到 57 个；校准路由仍可显式取得有界历史。preflight 响应约 `18 KB`，运动安全门不变。
- [x] 同样把 FullPlan 控制循环改为只读取当前 scan/vehicle/business/odometry，不在最高 20 Hz 的运动路径复制相机历史或做无关 TF 查询。
- [x] 在当前唯一确认人物可见时，短暂开启厂商 `/audio_track/follow_polar_control` 并采集 12 个联合只读快照；仓库视觉 12/12 均稳定为同一 track，但厂商极坐标 12/12 均为 `target_lost/distance=-1/head_buffer=-1`。随后使用同一 token 关闭，FullPlan 未启动、双轮速度为 0。这证明 FullPlan 目前不仅缺少单位映射，而且无法接收或稳定提供与仓库人物 track 对应的目标。
- [x] 修复厂商人物极坐标准备接口的完成竞态：HTTP 不再可能在 ROS SetBool 已返回但本地 done callback 尚未结算时返回 `pending=true`。55 个相关测试及 10 个 subtests 通过；实机启停分别同步返回 `started/stopped`，部署 SHA-256 为 `29fda040...92752`，Dashboard PID `6898`。
- [x] 实现并部署自有几何路线只读审计：逐项检查 profile、命令轴、车体包络、行程观测、障碍余量、独立停止、呼叫者目标、车辆状态和同一扫描路线走廊；只生成 dry-run，`movement_authorized` 固定为 `false`。实机返回明确 blockers，控制器 `idle`、轮速为 0、FullPlan 未启动。
- [x] 只读确认厂家运行配置中的包络候选：FullPlan 进程加载的矩形为 `0.32 × 0.24 m`、障碍余量候选 `0.25 m`；导航 costmap 使用 `0.18–0.21 m` 圆半径。因语义不同且没有独立实物验收，profile 只记录候选及配置 SHA-256，继续保持 `vehicle_footprint.verified=false`、`obstacle_clearance.verified=false`。
- [ ] 生成并部署完整运行 profile 前，仍需冻结非锚点视觉接收延迟上界、声源坐标正负号/麦克风到机身变换，以及厂商原生目标角度/距离/时序映射。范围组件通过不能单独开启运动。
- 先做静态、无运动、单呼叫者标定；不把厂商视觉跟随目标当真值。
- 标定产物写入版本化 profile，包含输入版本、样本角色、误差范围、适用条件和回滚方式。
- 采样器仍保留 `--plan static-six-phone` 作为工具能力，但本轮六段采集已取消，禁止因脚本存在而默认要求重新采样。

完成门槛：`/api/approach/preflight` 的 perception `ready=true`；profile 可从原始证据重建；独立留出样本未用于拟合。

### [ ] E2E-4 完成无运动的端到端 dry-run

负责人：Agent；需要用户配合的摆位会一次性写入 `FIELD_TODO.md`。

- 输入一次真实呼叫事件，输出呼叫者轨迹、粗方向、距离/位置、证据时间线和拟议停止点。
- 覆盖至少：单人、两人但只有一人呼叫、无人、目标离开、音频/视觉/LiDAR 任一过期。
- 全程不向底盘发送动作；歧义和过期场景必须失败关闭。

完成门槛：正确场景形成唯一可规划目标；所有负场景拒绝；审计记录能解释每次选择或拒绝。

### [ ] E2E-5 验证独立停止能力和受限轮式运动

负责人：Agent 控制与记录；用户负责现场看护、物理急停和清空路径。

- 先验证取消、超时、目标丢失、感知过期和急停都能让底盘停止。
- 再做低速、短距离、单目标 FullPlan 试验；每次只允许一个 operation。
- 验证机器人实际位移、方向、停止距离和最终轮速，不以 HTTP `accepted` 代替物理完成。

开始门槛：E2E-1 至 E2E-4 全部完成；机器人在轮式底座、未充电、路径净空、现场人员可触达硬件急停。

### [ ] E2E-6 完成“叫一声 → 主动靠近”的独立验收

负责人：Agent 组织、执行和出报告；用户只进行现场安全看护及自然呼叫。

- 冻结版本和验收方案后再采正式样本，开发样本不得回流为验收样本。
- 报告总次数、正确靠近、选错人、未移动、错误移动、超时、停止失败和适用场景。
- 任何错误选择人员、无目标仍移动或停止失败都按安全失败单列，不能被平均准确率掩盖。

完成门槛：预先冻结的受控场景全部达到约定标准，且每次运行可回放、可停止、可追责。验收标准须在正式试验前写定，不能根据结果倒改。

### [ ] E2E-7 工程化与发布

负责人：Agent

- 将 readiness、当前目标、证据时间线、运动阶段和停止原因接入 Dashboard。
- 建立跨服务启动、健康检查、资源预算、断线重连、原子部署和回滚。
- 建立一次命令的回归入口，覆盖事件绑定、融合、规划安全门、取消/急停和 API 契约。
- 更新 README、现场手册、数据保留策略和故障排查说明。

## 子模块任务的取舍

以下任务只有在阻塞上述关键路径时才升级，不再独立占据主线：

- 声源定位：首个闭环只要求能帮助区分人员候选的粗方向及可靠拒绝；暂不追求厘米级位置、声学距离或漂亮的连续角度。
- 新定位融合算法：当前是未部署的实验候选，旧回放改善前后混淆，但仍有约 21–30°偏差和覆盖率损失；在独立粗方向验收前不替换生产版本。
- 说话人身份：8093 为资源安全采用 `timing_only`。首个单呼叫者闭环依靠“本次讲话时间窗 + 方向 + 视觉轨迹”；多呼叫者身份识别列为后续增强。
- 多声源、房间声纹、精确仰角、音频测距、连续头部追踪：除非证明会阻塞 E2E-1 至 E2E-6，否则延后。
- Dashboard 美化、模型卡和长期性能优化：在静态 dry-run 通过后推进，不早于安全与正确性。

## 已有可复用基础

- Dashboard 已有 `/api/approach/preflight`、`/sensors`、`/calibration/sample`、`/start`、`/status`、`/cancel`。
- 已实现音频 `timing_only`、讲话事件采集序列、声源 `recent_observation` 去重消费、视觉人员跟踪、融合骨架、FullPlan/HeadOnly 资源让渡和安全门。
- 已有联合采样器、离线标定分析器、声源采样器以及原始 WAV/摆位记录。
- 本轮 Dashboard 全量单元测试为 `341 passed, 8 skipped, 31 subtests passed`；approach API、融合、ROS 适配、显式呼叫绑定的几何路线审计与声学融合测试均无失败。部分依赖实机/环境的用例被跳过；单元测试不代替端到端验收。
- 声学实验候选的固定回归为 232 passed、1 skipped、0 failed，但 `production_deployed=false`、`independent_acceptance_passed=false`。

## 当前分工

**Agent 现在继续负责：** 建立保守且可审计的逐帧视觉时间契约、完成最小静态关联 profile、核实 FullPlan 观测链、测试、部署、证据记录和 TODO 维护。

**用户当前没有 READY 事项。** 外部手机三轮时序采集已经完成；Agent 继续处理跨传感器时间契约、FullPlan 观测链和 motion-disabled dry-run，直到出现无法由软件或已有证据解决的现场阻塞。

## 证据与历史

- 原模块型 TODO（完整保留）：[`TODO_HISTORY_20261128.md`](TODO_HISTORY_20261128.md)
- 原现场采样历史（完整保留）：[`FIELD_TODO_HISTORY_20261128.md`](FIELD_TODO_HISTORY_20261128.md)
- 11 月 26 日运行审计：[`artifacts/approach-runtime-audit-20261126-final/report.md`](artifacts/approach-runtime-audit-20261126-final/report.md)
- 音频时间线轻量恢复：[`artifacts/audio-input-timing-only-20261127/report.md`](artifacts/audio-input-timing-only-20261127/report.md)
- 声学实验候选评估：[`artifacts/localization-optimization-20261128/summary.json`](artifacts/localization-optimization-20261128/summary.json)
- 静态呼叫事件、LiDAR 恢复与部署记录：[`artifacts/call-event-static-20261128/report.md`](artifacts/call-event-static-20261128/report.md)
- 视觉映射与采集延迟审计：[`artifacts/vision-mapping-audit-20261128/report.md`](artifacts/vision-mapping-audit-20261128/report.md)
- 已有数据复用与取消六段采集的审计：[`artifacts/existing-evidence-reuse-audit-20261128/report.md`](artifacts/existing-evidence-reuse-audit-20261128/report.md)
- 可重建水平人物方位组件及实时只读检查：[`artifacts/horizontal-bearing-profile-20261128/report.md`](artifacts/horizontal-bearing-profile-20261128/report.md)
- 机器人左为正的修正方位组件：[`artifacts/horizontal-bearing-profile-robot-left-20261128/report.md`](artifacts/horizontal-bearing-profile-robot-left-20261128/report.md)
- 两段人物—LiDAR 关联分析：[`artifacts/lidar-person-analysis-20261128T114816Z/robot-left-corrected/report.md`](artifacts/lidar-person-analysis-20261128T114816Z/robot-left-corrected/report.md)
- 厂家 OpenAPI 与无线链路审计：[`artifacts/vendor-openapi-audit-20261128/report.md`](artifacts/vendor-openapi-audit-20261128/report.md)
- 只读 LiDAR/视觉时序审计与实时负载修复：[`artifacts/approach-timing-audit-20261128T2206Z/report.md`](artifacts/approach-timing-audit-20261128T2206Z/report.md)
- 外部手机双路音频时序汇总：[`artifacts/audio-pipeline-timing-sessions/20261128T144115.608153Z/report.md`](artifacts/audio-pipeline-timing-sessions/20261128T144115.608153Z/report.md)
- 厂商人物极坐标只读审计与准备接口竞态修复：[`artifacts/native-target-readonly-audit-20261128T2250Z/report.md`](artifacts/native-target-readonly-audit-20261128T2250Z/report.md)
- 视觉序列映射跨 epoch 审计：[`artifacts/vision-sequence-mapping-audit-20261129/report.md`](artifacts/vision-sequence-mapping-audit-20261129/report.md)
- 自有几何路线只读审计：[`docs/architecture/geometric-route-audit.md`](docs/architecture/geometric-route-audit.md)
- 2026-11-28 工作日志：[`docs/worklogs/2026-11-28/README.md`](docs/worklogs/2026-11-28/README.md)

