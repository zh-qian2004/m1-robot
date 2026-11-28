# M1 机器人主动靠近用户

## 项目 Target

**用户叫一声机器人，机器人能主动靠近用户。**

声音方向、讲话事件、视觉人员、2D LiDAR、呼叫者关联和运动控制都是服务于该 Target 的子能力。声音方向只提供粗方向线索，不能单独决定身份、距离或直接驱动运动。

## 当前状态（2026-11-28）

**有问题：尚未形成独立的端到端成功证据。**

当前已打通呼叫/音频/视觉/LiDAR 的观测链，生成了显式不可运动的候选标定 profile，并新增只读几何路线审计。实机审计保持 `movement_authorized=false`，在运动轴、车体包络、行程观测、障碍余量、独立停止、目标位置和装车/充电状态未验证前拒绝移动。下一主线是验证这些运动安全门，再做低速短距离停止验收，最后做独立端到端验收。

## 仓库结构

- `dashboard/`：机器人状态、感知关联、运动控制与安全门。
- `audio_service/`：音频采集、讲话事件、声源方向与链路时序分析。
- `vision_service/`：人体检测、短时跟踪与视觉时间戳。
- `deploy/audio-agent-edge/`：机器人端语音 Agent 的部署与守护。
- `docs/`：技术文档索引、架构说明和按日期归档的工作日志。
- `TODO.md`：按端到端关键路径排序的工程 TODO。
- `FIELD_TODO.md`：仅列需要用户物理参与的事项。

## 安全边界

- 无唯一呼叫者、数据过期、目标丢失、路线不清、未装车、充电中或急停时禁止移动。
- 厂家接口返回成功不等于机器人已执行，必须用 ROS/硬件反馈闭环确认。
- 当前几何路线接口只生成 dry-run，不下发任何运动命令。

## 验证

```powershell
Set-Location D:\projects\m1-robot
.\.test-venv\Scripts\python.exe -m pytest dashboard\tests
```

2026-11-28 最新完整 Dashboard 回归：`338 passed, 8 skipped, 31 subtests passed`。

## 文档入口

- [技术文档索引](docs/README.md)
- [当前工程 TODO](TODO.md)
- [现场 TODO](FIELD_TODO.md)
- [2026-11-28 工作日志](docs/worklogs/2026-11-28/README.md)
- [几何路线只读审计](docs/architecture/geometric-route-audit.md)

