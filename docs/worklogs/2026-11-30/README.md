# 2026-11-30 工作日志

## 结论

**有问题。** 前半球V2仍缺前左、正前、前右的真实“呼叫—FullPlan—0.3米停止”成功证据；
本日完成的是感知时序、视觉居中、身份边界和厂家目标入口诊断，不能替代实际运动验收。

## 完成内容

- 部署只读`/api/approach/diagnostics/observations`，支持`latest_only=true`；只导出最新生产缓存、
  两个前序LaserScan和八个头部反馈，不主动轮询、录音、取图或控制硬件。
- 生产感知记录从八份完整LaserScan历史缩减到两个前序扫描，避免复制开销拖慢10Hz感知线程。
- 审计脚本不再在每轮调用约2.2秒的综合preflight；开始和结束仍执行所有权/车辆状态检查，
  中间只读取缓存。无底盘审计均确认准备token释放、控制器空闲、双轮`0/0`。
- 实现校准视觉居中：只发一次高层头部命令，验证提交回执、实际姿态、新帧、track/epoch和
  标定profile。实机机械限位样本2.619秒通过，头部到达约`-37.3°/-28.2°`。
- 允许大水平转头后一次受控track重编号，但必须同epoch、唯一人物且机身方向一致；若仅恢复俯仰，
  track变化仍拒绝，避免把另一个人接成原呼叫者。
- 接入原始LiDAR/头部ROS回调历史；开发单人静止链显式允许最多1秒前序scan和受200ms反馈间隔约束的
  头姿短时保持。严格产品时序门与运动授权未放宽。
- 保存单人现场元数据并离线重放：时序修复后有两帧进入真实视觉框—LiDAR前景检查，因表面跨越
  人物角域边界返回`surface_extends_beyond_person_box`，没有把背景当成人。人物离开后33帧均返回
  `unique_confirmed_person_required`。
- 厂家`/vision`日志确认失败polar持续为`has_face=false/head_pose_valid=false/distance=-1`；
  历史日志保留同一链在约200ms内产生`1.80m/27.2°`的正向目标，且该有效帧同样为
  `has_face=false/head_pose_valid=false`，因此人脸布尔值本身不是厂家目标成立的必要条件。
- 01:15前左端到端复测中，转写两次准确得到“到我这边来”，但Agent日志三轮均为
  `hasFunctionCall=false`；Dashboard、预锁、FullPlan和底盘没有收到任务。根因收敛为实时模型只口头
  答应而未选择工具，不是感知或厂家规划失败。
- 新增明确召唤短语的Connector确定性后备触发：250 ms内若模型已经调用靠近工具则取消后备，否则
  使用同一turn和speaker片段绑定直接启动原`m1_approach_caller`链；否定句、叙述句不触发。
- 发布并激活最终版本`edge-20261129-174158-fa27703-f20c3184`。首次激活后服务曾短暂停止，端侧守护进程
  自动恢复；最终`/readyz`返回`ready`，唤醒、音频输入、Realtime和后台模型在线。
- 01:48再次前左实测，入口已创建operation。校准居中把头部从约`0.3°`转至`32.9°`，唯一人物在
  同一epoch内由track `1226`迁移为`1233`，准备阶段随后再次换号；旧预锁以
  `head_search_target_changed`停止，FullPlan未启动、行程为0。
- 新增准备阶段稳定同人重编号门：连续至少3帧/150 ms、同epoch、唯一confirmed person、头姿窗口
  ≤1°且机身方位误差≤5°才更新预锁身份；单帧、多人、换epoch或方位变化继续拒绝。部署后本机与
  机器人`approach_perception.py`哈希一致。
- 继续比对01:48厂家底层日志：polar准备期间multitask从一个body变成两个body，无法选出唯一目标；
  准备关闭后约0.17秒才开始出现head检测。控制器原先把`native_target_unavailable`折叠成通用锁失败，
  会立刻释放厂家生产器。现保留具体失败原因，并在原有8秒静止采集期限内重试该启动缺口；
  `native_target_geometric_mismatch`等冲突仍立即失败，不会因重试掩盖换人或错误目标。

## 验证

- 最终关键Python回归：231项通过、1项跳过，另有176个subtests通过；“纯俯仰恢复换track”边界已覆盖。
- Agent完整软件链：16个场景通过，覆盖到达、目标丢失、无人、零延迟、有限补扫、当前画面、
  厂家并行视觉、Stop复位、换人拒绝和生命周期投影。
- 确定性召唤定向测试12项通过：覆盖“到我这边来”等正向短语、否定/叙述拒绝、模型工具调用去重，
  以及绕过模型选择后仍走相同utterance绑定和厂家靠近路径。
- 稳定track迁移修复后Dashboard全量540项通过、8项跳过；Agent完整链16场景继续通过，真正换人、
  方向变化和目标丢失场景仍阻断。
- 厂家polar启动等待修复后Dashboard全量542项通过、8项跳过；Agent完整链16场景继续通过；新增测试
  覆盖连续两轮无效polar后恢复，以及几何冲突不重试。
- 已部署`approach_person.py`；本机与机器人SHA-256均为
  `1d0d029e7a2c647f0abe7b65353ccd8bd6df155a91bc3725923c9807575c326f`。Dashboard PID `27999`、
  ROS在线；Agent进程`30336`恢复并报告Gateway、前端profile和后台模型ready，唤醒监听在线。
- 当前机器人遥测：`is_on_car=1`、`is_on_charger=2`、`is_charging=true`，控制器`idle`、双轮`0/0`。

## 下一步

机器人离开充电状态后，由单个静止呼叫者在前左约35°、1.5–2.5米处面向机器人自然呼叫。
复用现有采集与运行日志，不补录音；先验证厂家人脸polar、仓库人物/LiDAR预锁和FullPlan实际启动，
再扩展到正前、前右和±75°边缘点。

## 夜间前左复测：Agent 入口竞态

- 二元结论仍为“有问题”：02:31与02:33两次“到我这边来”均未创建Dashboard operation，
  因而没有进入HeadOnly、人员预锁、FullPlan或底盘运动。
- 日志确认第二次呼叫已有完整有效转写，且唯一speaker段与当前Gateway turn真实重叠；使用现行绑定函数
  按当时各个时间点重放均可得到`ready`。失败不是声源方向、视觉、LiDAR或厂家规划器造成的，而是
  实时模型工具调用先于本地证据汇合返回。
- 旧`ApproachIntentBridge`一旦看到模型调用`m1_approach_caller`就永久取消确定性后备触发，所以短暂
  绑定竞态没有第二次机会。第一次呼叫也记录为`approach_intent not_found`，与Dashboard空闲、
  `last_search=null`相互印证。
- 修复为：模型工具调用后保留3秒延迟复核；模型路径和确定性路径按同一turn派生同一client request id，
  并在Agent内共享一个Promise。原调用已进入Dashboard时不会重复HeadOnly或运动；原调用因讲话证据
  尚未汇合而返回时，复核可重新绑定并启动同一路径。
- `m1_approach_caller`新增最小诊断日志，只记录公开`status/reason/started`，不记录转写或音频。
  后续能直接判断失败停在讲话绑定还是已进入Dashboard。
- Agent测试28项通过，涵盖工具先于转写、模型与确定性路径并发合并、首次绑定未就绪后复核恢复，
  以及独立关联人员工具不触发caller复核；
  完整端到端软件回放16场景通过。
- 已发布并激活`edge-20261129-190609-fa27703-94a50980`，在线文件包含延迟复核和同turn请求合并标记，
  supervisor为`healthy`，Dashboard控制器空闲、停止目标仍为0.3米。
- 机器人在诊断期间电量约6%，随后上桩充电；发布未触发转头、底盘运动、录音或放音。
  修复后的实机前左接近仍需在充电完成并离桩后验证。

## 语音工具交互延迟优化

- 原链路把讲话绑定、Dashboard HeadOnly准备和启动观察全部放在一次模型工具调用里同步等待；日志中的
  单次讲话绑定约2.9秒，正常全链工具调用历史上约8–10秒，因此Agent在物理搜索期间长时间没有反馈。
- 现将`m1_approach_caller`改为精确取得当前tool-call上下文后立即返回`searching`；讲话片段绑定、
  HeadOnly、预锁和厂家启动继续在后台执行。缺失可信tool-call上下文仍立即失败关闭，不能凭普通对话运动。
- 模型路径与3秒确定性复核按turn共享后台任务；任务正在执行时直接加入，短暂绑定失败结束后仍允许复核
  重新绑定。已绑定utterance继续按原client request id缓存，避免重复HeadOnly和重复运动。
- 前台只报告“正在寻找”；后台真正确认运动后，lifecycle会主动发布`moving`，随后继续观察到达或终止。
  日志新增后台公开状态及耗时，不记录转写或音频。
- Agent回归30项通过，其中延迟绑定测试证明工具结果不等待speaker Promise；完整端到端软件回放16场景
  继续通过，覆盖到达、失败、换人拒绝及同turn去重。
- 已发布并激活`edge-20261129-200444-fa27703-2e312556`。在线Agent PID `11063`，Gateway、M1 profile、
  Qwen后台均ready；在线源码包含`approach_background`诊断标记。发布未触发录音、放音、转头或底盘运动。

## 13:44 实测：当前画面人物帧被串行 IPC 误判过期

- 两次`m1_approach_caller`分别在84 ms和11 ms返回`searching`，随后Dashboard于13:44:24和13:44:44
  收到`/api/approach/start`，说明语音入口和后台调度均已工作。
- 保存的`last_search`确认当前画面已有唯一confirmed person，track为`1779`；4.6608秒搜索中静音等待占
  4.0771秒，厂家HeadOnly和补扫均未启动。
- 当前画面候选进入居中前又执行播放状态IPC；该调用约耗时350 ms，使已接受人物帧超过`visual_aim`
  的800 ms年龄门，返回`Visual centering unavailable: visual_aim_evidence_invalid`。这是仓库串行时序缺陷，
  不是测试时充电状态、无人、声源定位或厂家FullPlan失败。
- 修复为：静音确认后优先读取同姿态最新人物帧；进入居中后先计算校准方位，再执行可能耗时的播放状态
  复核。复核仍能在发命令前阻止恢复播放，最终人物身份与新帧确认规则不变。
- 新增500 ms慢播放IPC回归；头部搜索82项和53个subtests通过，Dashboard全量535项通过、8项跳过、
  232个subtests通过；Agent端到端16场景通过。
- 只部署`head_tracking.py`，机器人端SHA-256为
  `315fde5c7aa0691733f6233d2730b0ef5855d925a8d855f0558f9508fc67d11f`，旧文件已按时间戳备份。
  Dashboard新PID为`29731`，ROS、音频、视觉、厂家控制和Agent均在线；部署未发送运动或头部命令。

## 14:25–14:50 无底盘闭环诊断与控制链减时

- 修正诊断脚本在Dashboard重启后只读取通用状态缓存的问题：`is_on_car`等字段为空时回退到专用厂家
  `/business/get_parameters`快照；仍强制双轮为0，并且只有显式`--allow-charging-head-only`才允许充电时
  运行无底盘头部诊断。
- 首次诊断穿过原800 ms时效门，视觉给出约`-24.8°`目标，头部从约`-0.3°`真实到达`-24.4°`；这证明
  ROS发布和厂家WBC执行均有效。失败转移到居中后的残差与最终帧验证，而不是“机器人没动”。
- 发现最终人物帧在验证前又经历一次约1.3秒播放IPC，导致已到位的新鲜帧被误判过期。现先验证人物帧、
  实际头姿、profile和身份，再读取播放状态；读取后仍要求播放空闲、控制权不变且头姿未移动。
- 旧播放轮询读取完整`/api/audio/status`，实机8次耗时147–619 ms，偶发超过600 ms超时。音频服务新增
  只返回共享仲裁器快照的`/api/audio/playback`，部署后8次耗时11–107 ms；未知或超时仍失败关闭。
- 首次转头后若同人新帧仍有超过5°残差，控制器现最多再执行一次由新帧计算的高层头部修正；5秒居中和
  15秒总预算不变，第二次换track、换epoch、方向不一致、播放恢复或第二次仍不合格都终止。
- 部署后无底盘诊断实际完成多次头部转动，双轮始终`0/0`，没有录音、放音或FullPlan启动。最后一次现场
  画面中的人物在转头后发生方向不一致的track切换，控制器以`Visual centering target identity changed`
  拒绝；因为没有可信呼叫者绑定且人物未受控保持静止，这不是V2成功证据，也不应放宽身份门。
- 回归：Dashboard全量537项通过、8项跳过、232个subtests通过；Audio Service全量725项通过、1项跳过、
  82个subtests通过；Agent完整链16场景通过。在线音频、视觉、ROS和厂家控制恢复，Dashboard PID为`30272`。
