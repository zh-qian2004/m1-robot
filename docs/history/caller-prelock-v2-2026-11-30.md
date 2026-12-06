# 前半球呼叫者预锁 V2（历史设计）

> 记录 2026-11-29 至 2026-11-30 的几何预锁设计、参数和验证。现行链路见[前半球呼叫者主动靠近 V2](../architecture/caller-prelock-v2.md)。

更新：2026-11-29

## 目的

把本轮“过来”讲话绑定到前半球呼叫者，先核验当前画面，必要时用厂家 HeadOnly 转头找人，再用视觉人员、实时
头姿和 2D LiDAR 形成 `base_link` 下的单人候选并核对厂家 `/audio_track/polar_target`。
只有预锁一致，才启动厂家 FullPlan 靠近；仓库不重新实现局部规划和路径跟踪。

## 厂家能力复用

厂家同时提供 `/start_to_control_head`（HeadOnly）与 `/start_to_audio_track`（FullPlan），
二者使用同一 `audio_track_msgs/action/StartAudioTrack` 契约。HeadOnly 负责厂家已有的声音引导、
视觉人员与头部控制，feedback `5/6` 分别表示看到/未看到人员；FullPlan 在此基础上接管底盘
规划。仓库只持有自己启动的 action goal，并使用厂家 stop/cancel 收尾，不发布低层头部电机话题。

相机约半视野与 ±38° 头部偏航组合，理论上能覆盖约 ±84° 的前半球区域；未检出时使用下文有限补扫。
理论视野不是人物识别或实机搜索覆盖的验收结果。

## 坐标约定与证据范围

仓库内用于关联和规划的目标统一采用`base_link`：`x`向前、`y`向机器人左侧、`z`向上，
水平角`atan2(y,x)`以度表示，左正右负；距离采用米。距离0.3米指该目标坐标系中的水平径向距离，
不是机器人外壳到人体表面的独立量测。

| 输入 | 转换约定 | 当前证据边界 |
| --- | --- | --- |
| 声源 | 输出`base_link`方位；只供前半球粗方向 | 现网指纹算法存在前方无输出，不能用实验fusion结果代替 |
| 视觉框 | `-degrees(atan(0.0032121434*u_px-1.6211163238))`，再加`head_yaw-0.3°` | 像素模型和左正符号有静态标注；转头后的完整三方向关联仍待验收 |
| LiDAR | `laser_frame`点先用保存外参变换，再按经验配置将横向分量乘`-1` | 这一符号修正与外参共同构成经验映射，不把原TF单独当成最终左正坐标 |
| 头部 | 反馈yaw正值用于左侧；命令pitch25°对应反馈约−28.2° | 左右到位已实测；头姿与人物关联需另外验证 |
| 厂家polar | `angle`按degree、左正；`distance`按m | 当前单人开发映射，必须逐次与视觉/LiDAR核对；严格标定仍未通过 |
| 运动 | 由FullPlan消费厂家目标并规划，仓库不把角度直接变成底盘命令 | 原始轮速/里程单位未验证，不能直接作为米/秒或位移 |

以上冻结接口约定，不代表所有传感器外参、时延和物理方向已经完成独立实测。

## 数据链

1. `POST /api/approach/direction` 从本轮 utterance 的确定时间窗内选取至少两次一致声源观测，
   生成稳定 `call_event_id`、`utterance_id`、方位和扇区；背后目标明确拒绝。`/api/approach/start`
   本地执行 HeadOnly 后，若短指令内自研 DOA 不足，可以使用“本次 action feedback=5、stop 已确认、
   带单调时钟完成锚点”的头部 yaw 作为单人开发粗方向；该证据通过服务内部参数传递，HTTP 客户端
   不能伪造，并且仍不替代后续视觉和 LiDAR 锁定。当前画面、并行视觉或有限补扫命中时，
   使用匹配历史帧的视觉框与实际yaw求粗方向并保留人物身份，不要求伪造厂家feedback5。
2. `POST /api/approach/prelock` 或 `/api/approach/start` 在播报结束后原有的 0.8 秒安静等待内，
   同时核验当前画面的新鲜唯一人物；合格则无需启动 HeadOnly。否则进入最多 6 秒的厂家阶段，
   同时观察厂家 feedback 和视觉；视觉命中后停止自有 goal，重新确认同一人物和稳定头姿。
   仍未找到时，在同一个 15 秒总预算内有限补扫。详见下文快速路径与补扫边界。
3. 搜索完成后短暂启用 `/audio_track/follow_polar_control`，等待新帧，再只选择
   声源窗之后的视觉/头姿/LiDAR 记录。
4. 经验相机水平角先得到相机相对方位，再叠加稳定的实时头部 yaw 差，转换到
   `base_link`（`x` 前、`y` 左、左正右负）。
5. 在该方位角域中选择唯一 LiDAR 前景簇，输出 `(x,y)`、距离、不确定度和 person track 锁。
6. 厂家 polar 与仓库几何目标未同时一致前，`motion_ready=false`，不会启动 FullPlan；一致后
   `/api/approach/start` 才提交厂家 Full action。

## 开发门与停止边界

第一版实验室 V2 允许单人、静止、空旷环境。`development_perception` 可用 80 ms 有界
receipt-time 代替尚未独立标定的产品级采集延迟，但不会跳过以下条件：本轮讲话绑定、前半球、
新鲜帧、头姿在融合窗内稳定、唯一兼容人员、LiDAR 前景形状、厂家目标一致性。

视觉结果与 LiDAR scan 分别异步发布，HTTP 轮询的同一 record 不代表同一采集时刻。LiDAR 的 source
capture 还可能比 ROS receipt 早约 `0.22–0.30 s`，因此与某视觉帧同步的 scan 可能到稍后的 poll
record 才首次可见。预锁只复制最近感知窗口，按 `source_capture_mono/stamp_mono` 跨 record 配对；
允许 scan 的 receipt record 更晚，但 scan capture 必须不晚于目标视觉 record 的收集时刻，避免借用
真正的未来数据。选择仍须满足原 `max_skew`，并保留更早同步 scan 做距离时序一致性检查；没有同步对
时不放宽门槛，只在 8 秒 acquisition 期限内保持底盘停止并重试
`sensor_time_mismatch/range_history_unavailable`。

严格产品 profile 尚未独立标定视觉与 LiDAR 的 capture-to-receipt latency。开发门因此不能把视觉
detector receipt 与 LiDAR header capture 当作同一种时间；二者在单人实验室范围统一使用机器人
monotonic receipt estimator，并各保留 80 ms 不确定度。当前 scan 与视觉仍必须满足原 `max_skew`。
前一 scan 只用于静止目标的短时距离一致性：它必须新鲜、早于当前 scan，且完整区间由稳定头姿反馈
覆盖，但不再要求它也与同一张当前视觉帧重叠；否则约 4 Hz 的 poll history 需要把两帧 LiDAR 同时
塞进不足 100 ms 的视觉窗，物理上不可满足。该例外只存在于 `post_vendor_head_aim` 单静止呼叫者模式。

`/api/approach/direction` 与 `/api/approach/prelock` 均声明
`movement_requested=false`、`movement_started=false`。prelock 只管理 polar 生产者的本地所有权；
结束时释放自己启用的生产者，不停止外部已有生产者。

HeadOnly 搜索与 FullPlan 启动之间使用 base-control epoch：搜索期间到达的 Stop 会使 epoch 变化，
随后 FullPlan 启动被拒绝。机器人未装车或仍在充电桩上时不启动 HeadOnly，直接由运动前置门拒绝。

## FullPlan 开发适配

`/api/approach/start` 现已复用同一预锁链作为 FullPlan 启动门。实验室开发配置只在单人、静止、
前半球范围启用厂家 polar 的 degree/metre 映射；严格 `approach-calibration.json` 仍保持
`native_target_mapping.verified=false` 和 `motion_allowed=false`。预锁必须同时获得唯一人员、
LiDAR 距离、稳定头姿和厂家 polar 几何一致性，否则任务在调用厂家 FullPlan 前结束。

通过启动门后，控制器复用 `/start_to_audio_track`，不自研局部规划或底盘轨迹。运行中继续用原
track/epoch 锁核对仓库目标与厂家 polar，监测 Action、车辆反馈、时长和行程；失配、丢失、取消
或异常会调用原生 stop，并独立补发 `MOTION_STOP`。`starting/approaching/stopping/arrived` 分开
报告，厂家 ACK 和 feedback 都不会单独被当作“已经到达”。

厂家参数中的 `0.30 m/s` 只作为开发阶段 `vendor_config_time_upper_bound`，状态明确保留
`travel_limit_fallback_verified=false`。部署时机器人在充电且未装车，start 冒烟被物理状态门
拦截，FullPlan 未启动、轮速保持 `0/0`。

## Agent 工具边界

端侧 `m1_approach_caller` 只接受与当前 tool-call 精确匹配的 turn 上下文，再从 speaker/utterance
服务取得该轮讲话时间窗。speaker 段必须与本轮 Agent turn 在 receive-time 上真实重叠；旧的 3 秒
pre-roll 不再参与关联，因此机器人上一句 TTS 尾声不会与当前用户指令组成歧义候选。上下文缺失、
讲话尚未就绪或调用期间被新轮次覆盖时保持停止，不会退回旧的固定向前动作。

工具现在调用 `/api/approach/start` 并由现有 lifecycle 在后台继续观察同一 operation。Dashboard
完整诊断仍保留 call event、方向、track、LiDAR、polar、action 与停止证据；实时模型只接收
`searching / moving / arrived / not_found`、是否开始/到达和必要的可操作原因。生命周期通知同样
只发送“开始靠近 / 已到达 / 已停下”，不把传感器、规划器、内部状态名或任务编号注入对话。

发布 `edge-20261129-072545-fa27703-33e3de2b` 将 Client Action 默认时限从 5 秒扩为 20 秒，覆盖
最长 6 秒 HeadOnly、预锁和 FullPlan 启动的有界链路。首次前左实测中 HeadOnly 已得到 feedback
`5` 并正常停止，但旧版因工具 5 秒超时和短指令 DOA 两帧硬门没有启动 FullPlan；当前发布已修复
这两个入口问题，仍等待同站位复测形成真实运动证据。

待机唤醒链路将 Realtime provider 预先建连但保持输入静音。本地 KWS 命中时，“你好 M1”之前的缓存
只作为本地控制证据丢弃，不再回放成模型用户轮；检测后的“过来”等命令音频仍在 `voice.ready` 前缓存。
这消除了模型先回答唤醒词、再与真正命令重叠的约 5 秒交互路径。

## LiDAR 自恢复

Approach ROS transport 为 `/lidar_enable`（`std_srvs/srv/Trigger`）维护无重叠、带超时的恢复器。
scan 超过 0.8 秒未更新时触发，失败后至少等待 5 秒再试；scan 恢复即停止请求。2026-11-29
实机验证从无 scan 恢复到约 447 个有效点且序列持续增长。

## 当前剩余

- 厂家当前0.3米StopHold与关闭人员边缘提前停规则的实际接近/停止表现；
- 有限补扫在真实前半球人物上的覆盖与关联；代码和左右头部动作已验证；
- 前左、正前、前右三点的头部 yaw 符号、几何位置和厂家 polar 一致性实测；
- 前左、正前、前右三次 Agent → HeadOnly → FullPlan → 到达停止的端到端实测。

## 发布前集成回放与时序补全（2026-11-29）

`deploy/audio-agent-edge/test/replay-approach-chain.mjs` 使用已保存的两次真实讲话时间记录，执行实际
Agent 工具、DashboardClient、FastAPI 路由、生产 profile、融合、控制器和 lifecycle。原始视觉框、
LaserScan、头姿和厂家动作反馈由 `dashboard/tests/approach_replay_bridge.py` 模拟；报告明确声明
`hardware_simulated=true`、`physical_success_evidence=false`，不验证 KWS/ASR 准确率或实际位移。
它不连接机器人、不录音、不放音。发布脚本对最终组装 stage 强制执行同一回放；回放失败不部署。

时间回放暴露了此前局部测试遗漏的条件：当视觉/LiDAR receipt 很新，±80 ms 不确定度窗口可能超出
当前头姿反馈。预锁现以调用时刻评估，允许已经收到的后续头姿覆盖较早的视觉/雷达帧，并保持原有
新鲜度、头姿稳定和最大时间差。运行中只有头姿窗口暂未覆盖时才择取较早完整帧；最新视觉必须仍是
同一 epoch/唯一人物，且最新厂家 polar 必须仍与目标一致。最新人物消失或厂家目标变化立即停止。
预锁的暂态窗口缺口在既有 8 秒期限内静止重试，不生成未来反馈或放宽阈值。

重启遗留的未闭合 speaker 段和 Gateway turn 都按既有 10 秒关联窗口排除；近期 pending turn 与
真实跨轮重叠仍失败关闭。每个任务内部状态保存稳定 `call_event_id`、本次 `head_search` 和
`prelock_diagnostics`，避免后来一次寻人覆盖前次失败证据；这些字段不注入普通用户对话。

## 到达距离合同

厂家跟随点与StopHold是独立参数。2026-11-29已将StopHold从1.35改为0.8米，关闭70px图像边缘
提前停止开关。随后用户将目标进一步指定为0.3米：厂家跟随点、StopHold与Dashboard默认值同步调整，软件判定带为0.25–0.35米。
原0.65米过近终止改为0.2米，避免阻挡到达目标；保守速度×时间行程预算改为3米，15秒执行期限保持。
判定带不是测距精度声明；厂家其余规划、目标丢失和停止机制保留，Agent不硬编码默认值。
厂家参数在节点构造时载入，工具要求原文件哈希、备份receipt、新PID/启动时间及真实ROS参数回读；
单纯SetParameters成功不算生效。`arrival_contract`只报告配置，实际到达仍须测距及独立停稳证据。

## 有限补扫与俯仰坐标（2026-11-29）

搜索总预算15秒。当前画面快速核验未通过时，保留最多6秒厂家阶段（包含前面的安静等待）；
未见人时停止自有goal，再通过厂家高层
`/ControlHeadMotion_topic` 扫描近侧端点、中位、对侧端点（yaw±38°）。每姿态最多3秒，失败在剩余
预算内归中；超时、Stop或控制权变化后不追加动作。厂家的WBC负责零点、限位和MCU转换，仓库不直发MCU。
借用的持久HeadOnly会话不被擅自停止，也不产生“已停止”的伪证据。

2026-11-29无人实机诊断发现，无目标时耗满每个姿态的等待时间，会使最后一侧在总预算内未被访问。
现在稳定头姿后若连续两张不同序列、时间递增、同epoch的新鲜画面明确`tracks=[]`，该点即可提前结束。
重复、陈旧、缺字段、未确认人物和多人物均不会当成空画面；正向锁定仍使用原来的唯一确认人物门。
初次稳定后若头姿暂态失配，丢弃此前的空帧或人物证据，在原单点期限内重新等待同一姿态稳定；
不重新下发转头命令、不延长期限，也不放宽角度容差。重新稳定后必须再取得新画面。
播放状态查询间隔从HTTP读取完成时计时，避免慢查询在每次检查时被连续重复。总搜索预算仍为15秒。
诊断报告分别记录计划方位、访问方位、未访问方位和空画面证据，不能把“搜索结束”写成“扫描全部覆盖”。

厂家命令pitch和原始HeadPosition反馈不是同一坐标：当前用户配置为方向反转、补偿3.51°。
旧startup=-25命令偏离视觉标定头姿；HeadOnly和FullPlan现均设startup=25，沿用厂家的7°/10°回拉阈值
及yaw PID。补扫同样命令25、期待反馈-28.2。五次转头实测稳定反馈-28.20～-28.99；开发profile使用
1°俯仰容差，严格profile的0.5°保持。发布成功、短暂无变化的旧反馈，都不能替代预期俯仰到位。

厂家feedback5若头姿错位，同样先纠正俯仰、重新等待唯一人物。补扫产生独立的
`bounded_head_sweep`证据，保留原厂家feedback；方位复用已标定视觉框模型和实际yaw，后续预锁
必须仍为同一track/epoch，并通过LiDAR与最新厂家polar核对。它不把看到人直接当作可移动。

HTTP预算23秒、Client Action预算28秒；内部姿态、扫描、传感器诊断不逐项注入实时对话。

## 搜索并行化（2026-11-29 晚间）

旧流程只等厂家feedback，再转头补扫，视觉即使已经看到人也不能提前完成搜索。此前11.26秒实机记录中，
前6.72秒消耗在厂家阶段及收尾；它不能当作单帧人员检测耗时，也不能证明人物从请求开始就已在画面内。

- `current_view_visual`：在原有0.8秒安静等待期间观察当前视野。厂家会话必须明确空闲；
  搜索开始后的头姿反馈需稳定至少0.25秒、俯仰满足标定，新人物帧晚于稳定时刻，且只有一个确认人物。
  通过后不启动HeadOnly、不发转头命令；保留原厂家feedback，`commanded_by_repository=false`。
- `vendor_concurrent_visual`：自有HeadOnly运行时同步检查相同的视觉条件。出现候选即停止自有goal，
  随后重新取得稳定头姿及同track/epoch的新帧，再交给预锁。通常复核最多1.5秒；
  装车实测发现厂家Stop会重置俯仰，若停止后的新鲜头姿稳定后偏离候选方向或标定俯仰，
  仅发一次厂家高层修正，恢复原候选yaw与pitch25，复核最多5秒且仍在原15秒总预算内。
  换人、无新帧、播放恢复或控制权
  变化会拒绝该次结果。借用或外部goal不被提前停止；没有视觉候选仍沿用厂家结果与有限补扫。
- 两条路径都按视觉历史中的帧号、接收时刻、track/epoch和实际头姿验证证据，用原相机模型加实际yaw求方位。
  有效DOA仍优先，但不能抹掉已选人物身份；声学与视觉方向超过原角差门槛时拒绝。
  之后仍需新鲜视觉/LiDAR、厂家polar和运行时目标一致性，不能直接从“看到人”进入运动。
- `head_search.timings`记录quiet/vendor/post-stop-visual/sweep/total毫秒耗时，仅用于内部日志和诊断。
  新软件回放运行实际搜索控制器，外部反馈及时间为模拟；实机加速幅度另行验收。

`post_stop_correction`记录是否尝试、目标姿态、实际反馈与确认结果；`visual_checks`保存三个阶段最后
一次头姿、帧序号与人物身份检查。不保存图像，不把恢复后的另一条person轨迹认作原人物。
停止后恢复失败会结束本次搜索，不能再转入补扫并静默重选目标。

无人为呼叫时，可通过既有`audit-live-horizontal-association.py --production-geometry`诊断人物几何。
加`--execute`才短时启用厂家polar生产者并保存视觉框、LiDAR与头姿元数据，结束释放自己的准备token；
复用生产融合和厂家匹配函数，始终标记`caller_binding_verified=false`、`motion_ready=false`。
独立头姿采样避免慢联合HTTP快照造成假反馈缺口；原200ms间隔门保持，超出就报告未知，不能宣称预锁通过。

## 生产缓存与校准视觉居中（2026-11-30）

感知后台保存ROS回调的原始时间戳和序列，不在HTTP读取时重打时间。每个生产记录保留当前scan、
两个前序scan和最多16个头部反馈；两个前序scan足以验证静止目标的短时距离一致性，避免八份完整
LaserScan数组在10Hz记录中持续复制。诊断接口`/api/approach/diagnostics/observations`可用
`latest_only=true`只返回最新记录、两个scan历史和八个头部反馈。它不轮询传感器、不建立锁、
不取图、不录音，也不授权运动。

开发范围的`post_vendor_head_aim`允许前序scan最多保留1秒，但当前scan、视觉和厂家目标仍使用原来的
新鲜度/同步门。头部在无其他控制者且反馈值保持稳定时，可以在已验证的最大反馈间隔内做短时零阶保持；
输出记录`coverage_extrapolation_ms`和`coverage_kind`。严格产品路径不启用这两个开发字段。

视觉人员出现但未居中时，使用经验水平角模型计算目标yaw并下发厂家高层头部命令；若到位后的同人新帧
仍超过5°，允许在原5秒居中预算内再下发一次由该新帧计算的残差修正。最多两次，不能延长15秒搜索总预算；
确认条件包括命令提交、实际yaw/pitch、同profile、新帧和身份。机械限位处允许残差保留，但初末未裁剪方向必须一致。
大水平转头可能使detector重建track；仅当水平命令幅度超过居中容差、同epoch唯一人物且标定机身方向
保持一致时，允许一次受控track迁移；第二次迁移、纯俯仰恢复、未实际发命令或方向变化时一律拒绝。

头部控制循环不再读取包含捕获、ROS、回声和历史统计的完整`/api/audio/status`，而使用音频服务的轻量
`/api/audio/playback`。该接口只返回共享播放仲裁器快照；实机8次读取为11–107 ms，而旧接口为
147–619 ms。人物帧在播放IPC前完成新鲜度与几何验证；IPC后仍重新确认播放空闲、控制权未变化和实际头姿
未移动，因此降低延迟不等于在播放状态未知时继续动作。

厂家polar生产者位于`/vision`并依赖人脸。现场失败帧明确为`has_face=false`、
`head_pose_valid=false`、`distance=-1`；历史正向帧为`1.80m/27.2°`。因此body detector看到人不等于
厂家FullPlan已有目标。首次V2现场验收要求呼叫者面向机器人，同时通过仓库人物/LiDAR和厂家人脸polar；
不能因无脸样本的`target_lost`直接切换Navigation或自研控制器。
