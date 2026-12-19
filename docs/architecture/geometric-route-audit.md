# 几何路线只读审计

`/api/approach/route-audit` 使用本地视觉、头姿和 2D LiDAR 估算横移及前进路线。接口只返回诊断结果，不控制底盘，也不参与 [FullPlan 靠近任务](caller-prelock-v2.md)的启动判断。

## 调用方式

| 请求 | 行为 |
| --- | --- |
| `GET /api/approach/route-audit` | 查看最近一次关联快照。没有指定呼叫事件，结果包含 `call_event_id_required`。 |
| `POST /api/approach/route-audit` | 提交 `utterance`，按指定讲话时段关联目标并检查路线。靠近任务进行中时返回 HTTP 409 和 `approach_busy`。 |

按讲话时间审计前，先[开启本地观测采集](caller-prelock-v2.md#按需采集本地感知记录)，并持续到查询结束。

诊断参数 `stop_distance_m` 取值为 1.20–2.00 米，默认 1.20 米。它只用于计算候选路线的剩余距离。FullPlan 靠近任务的停止目标为 0.50 米。

## 检查内容

- 呼叫事件与目标是否对应同一次讲话，目标是否唯一、位于前半球且观测时间和位置误差在允许范围内。
- 标定配置、命令方向、车体包络、行程观测、障碍余量和独立停止反馈是否经过验证。
- 机器人是否已装车、未充电且无硬件故障。
- 同一帧雷达扫描是否足够新，能否证明横移和前进所需空间可通行。未知射线不能证明通道畅通。

## 如何读结果

返回结构为 `m1-geometric-route-audit/v1`。`dry_run_ready=true` 表示能生成模拟路线。未满足的条件列在 `blocking_reasons` 中。无论结果如何，`dry_run_only=true` 且 `movement_authorized=false`。

实现见 [Dashboard 路由](../../dashboard/src/main.py)和[路线审计](../../dashboard/src/approach_route.py)。
