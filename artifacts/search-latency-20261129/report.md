# 搜索链路提速：2026-11-29

## 结论与范围

**有问题。** 前半球V2仍缺独立的前左、正前、前右实际接近和0.3米停止证据。本轮解决搜索链路的串行等待，
完成代码、软件回放和部署；Agent没有发起新录音、放音、转头或底盘动作。实机加速幅度尚未测量。

上版实机搜索耗时11.26秒，其中请求开始至首次补扫命令约6.72秒，用在厂家阶段及收尾。
该记录不能作为人员检测模型单帧耗时，也无法证明人物从请求开始就已出现。
原始证据见[上版搜索诊断](../v2-live-search-20261129/report.md)。

## 改动

1. 原有0.8秒安静等待期间同步核验当前画面。稳定头姿、新鲜唯一人物满足条件时，直接完成搜索，
   不启动HeadOnly、不发转头命令。
2. HeadOnly运行时同时检查视觉。候选出现后停止自有goal，重新确认稳定头姿和同track/epoch的新帧，
   无需等满厂家阶段。无候选时保留原厂家反馈和15秒总预算内的有限补扫。
3. 两类视觉证据都按历史帧号、时刻、身份、头姿验证。有效DOA保持优先，但不能绕过视觉身份或方向失配；
   后续仍执行视觉/LiDAR与厂家polar一致性预锁，再由FullPlan执行。
4. 每次操作保存视觉证据、是否启动厂家会话及分段耗时。诊断脚本同时输出这些字段；普通Agent对话不增加状态播报。

当前画面需校准俯仰到位，因此不能承诺任意初始姿态都走最快路径。并行候选停下后换人、帧过期、播放恢复、
控制权变化等均拒绝该次结果；不提前停止借用或外部会话，不伪造feedback5。

## 软件验证

- 头部控制、ROS适配、头部命令、感知和靠近控制器合并回归：178 tests、105 subtests通过。
- Python完整链回放：12 tests、14 subtests通过；补充操作投影后，新路径2 tests、8 subtests再次通过。
- 实际Agent工具/客户端 → FastAPI → 搜索控制器 → 感知融合 → 靠近控制器 → lifecycle：14个场景全部通过。
  新路径使用真实`HeadTrackingController`，只模拟外部传感器、厂家动作和时间；旧场景继续回归。
- 两类新正例在左/中/右软件几何下到达模拟0.3米；两类换人负例均在FullPlan启动前拒绝。
- 当前画面回放为900毫秒，厂家并行视觉回放为2450毫秒。**这些是虚拟时间测试结果，不是实机耗时，
  不可与上版11.26秒直接计算加速比。**

完整链JSON保存在本机`chain.json`，包含生产源码/配置SHA-256和全部场景结果；不提交原始运行JSON。

## 物理验证状态

21:24本地诊断入口检查到`is_on_car=0`、`is_on_charger=2`、`is_charging=true`、轮速0/0，
在发起搜索之前拒绝；`physical-check.json`明确记录`search_requested=false`。
因此本轮没有实机搜索或靠近试验，未要求用户补采或口头复测。

厂家只读参数回读确认新进程PID2614仍加载跟随点/StopHold 0.3米、head buffer stop关闭、
HeadOnly/FullPlan启动pitch25。它是重启后配置保持证据，不是物理停止距离验收。

## 部署与运行核验

- 四个Dashboard模块备份到机器人`/userdata/developer/dashboard/backups/before-search-fastpath-20261129`，
  暂停语音Agent、重启Dashboard后恢复Agent。Dashboard新PID19626；既有Agent发布包保持不变。
- 21:31起只读核验连续三轮：音频、声源、视觉、Dashboard、Agent均正常，状态一致。
  15项源码/配置比对中14项相同；唯一差异是此前明确保留的现网`localization/dsp.py`，本轮没有切换DSP算法。
- 本轮修改的`head_search.py`、`head_tracking.py`、`approach_perception.py`、`approach_person.py`
  均与机器人文件SHA-256相同。控制器idle，原生FullPlan无活动会话，双轮0/0。
- 本机`http://127.0.0.1:8080`转发已恢复并验证可访问。最终head-tracking显示disabled、无新search、无遗留goal。

详见[运行核验](../search-latency-runtime-20261129/report.md)。
下一步在装车离桩后，用同一诊断脚本核验实际搜索耗时；真实呼叫靠近沿用自然交互日志，不新增采样流程。
