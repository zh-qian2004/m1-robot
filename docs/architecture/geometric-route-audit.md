# 几何路线只读审计

> **2026-11-29 路线修订：** 本文仍保留为自研兜底路线的审计记录，但不再代表 V2 默认运动方案。厂家 FullPlan 已确认包含局部规划、障碍检查、路径跟踪、近人减速和停止；厂家 Navigation 已确认接受 `map` 坐标目标。当前优先适配 FullPlan，其次适配 Navigation，只有两条厂家路线均被明确证伪时才继续本几何脉冲路线。详见 [`artifacts/vendor-motion-reuse-audit-20261129/report.md`](../../artifacts/vendor-motion-reuse-audit-20261129/report.md)。

日期：2026-11-28  
实现：`dashboard/src/approach_route.py`  
接口：`GET/POST /api/approach/route-audit`

## 目的

厂家 FullPlan 当前不能把厂家内部目标可靠映射到本次呼叫者。几何路线审计提供一条自有、可解释的替代路径：先判断现有呼叫者目标和传感器证据是否足以规划，再生成只读 dry-run。它不是运动执行器。

## 输入与门控

审计读取当前呼叫者关联、候选 profile 和同一时点传感器快照，并逐项验证：

- POST 请求显式携带本轮 `utterance`，生成稳定 `call_event_id`，且讲话绑定与目标锁的 `utterance_id` 必须一致；
- profile 已验证且允许用于几何路线；
- `move_forward`、`strafe_left`、`strafe_right`、`motion_stop` 的机器人坐标轴语义已验证；
- 车体包络、行程观测、障碍余量和独立停止反馈已验证；
- 唯一呼叫者目标存在，年龄和不确定度在界内，且不在机器人后方；
- 机器人已装车、未充电、无硬件故障；
- LiDAR 扫描新鲜，并能从同一扫描证明横移与前进路线走廊净空。

LiDAR 适配层保留有限命中、正无穷和其他未知射线三类证据。即使某驱动惯例把 `+∞` 用作“量程内无回波”，在该语义没有独立验证前，路线审计仍不能把它当作可通行空间；NaN、负无穷和越界值始终是未知。

任一条件不满足都会形成明确 blocker，不进行猜测或降级授权。

GET 只用于观察最近一次关联快照。它没有调用方显式给出的呼叫事件，因此固定产生 `call_event_id_required`，不能成为 ready 路线。POST 才是后续无运动端到端 dry-run 的入口；它仍然不授权运动。

## 输出与安全语义

输出 schema 为 `m1-geometric-route-audit/v1`。当全部门通过时，最多生成“横移 → 前进”的 dry-run 阶段；禁止使用仅按持续时间估算距离的开环动作。

无论结果如何：

- `dry_run_only=true`；
- `movement_authorized=false`；
- 不调用运动控制接口；
- 不改变 FullPlan、导航或底盘状态。

## 2026-11-28 实机结果

实机接口返回 `dry_run_ready=false`、`movement_authorized=false`。阻塞项包括路线/命令轴/车体包络/行程观测/障碍余量/独立停止未验证，呼叫者几何目标不可用，装车与充电状态不满足或不可确认，以及路线走廊净空不可用。

23:57 部署显式呼叫绑定版本后，GET 因 `call_event_id_required` 阻断；POST 对不完整诊断事件生成稳定 `call_event_id` 后，因 `call_event_binding_unverified` 和感知标定缺口继续拒绝。Dashboard PID 为 `31110`，审计期间控制器为 `idle`，双轮速度为 0，FullPlan 未启动。这个结果证明 fail-closed 门控生效，不证明机器人已经能够安全靠近用户。

