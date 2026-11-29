# M1 机器人主动靠近用户

## 项目 Target

**用户叫一声机器人，机器人能主动靠近用户。**

声音方向、讲话事件、视觉人员、2D LiDAR、呼叫者关联和运动控制都是服务于该 Target 的子能力。声音方向只提供粗方向线索，不能单独决定身份、距离或直接驱动运动。

## 当前状态（2026-11-30）

**有问题：前半球 V2 尚未形成独立的端到端成功证据。**

正前方固定动作 MVP 已实测成功。当前链路为“本轮呼叫绑定 → 当前画面核验、厂家 HeadOnly 与视觉并行搜索、必要时有限补扫 → 视觉/LiDAR 与厂家 polar 一致性预锁 → FullPlan → 到达停止”。按用户最新要求，厂家停止门槛与默认目标调整为0.3米；头部命令与反馈的俯仰差异已修正。左右转头实测通过，发布包完整软件回放通过，但前左/中/右的实际接近与停止尚未验收，V2 仍为**有问题**。当前优先级见 [TODO](TODO.md)。

晚间实机诊断修复了漏扫最后一侧、头姿暂态跳过当前点的问题。最终补扫在11.26秒检测到唯一人物，未绑定呼叫或启动底盘；[搜索验证报告](artifacts/v2-live-search-20261129/report.md)保留了失败和修复后的证据。

随后增加两条视觉快速路径以减少串行等待；同人锁定、LiDAR和厂家目标一致性继续执行。新路径的验证与部署见[链路提速报告](artifacts/search-latency-20261129/report.md)，模拟耗时不代表实机耗时。

装车复测后补齐厂家Stop复位头姿的适配，并行视觉实机5.664秒确认原人物、无补扫；这是寻人组件结果。
11月30日继续部署了校准视觉居中、受控track重编号、原始LiDAR/头姿回调历史和轻量诊断接口。
现场无底盘诊断证明厂家polar依赖人脸：失败帧为`has_face=false/head_pose_valid=false/distance=-1`；
历史日志同时保留一次厂家在约200ms内取得`1.80m/27.2°`人物目标的正向记录，所以尚不能判定FullPlan不可用。
当前遥测为已装车但仍在充电，控制器空闲、双轮`0/0`；实际靠近测试仍需离开充电状态并让呼叫者面向机器人。
见[人物几何诊断](artifacts/person-geometry-live-20261129/report.md)。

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

完整软件链离线验证（不会连接机器人或放音）：

```powershell
node deploy/audio-agent-edge/test/replay-approach-chain.mjs
```

`sync-edge.ps1` 对实际组装后的发布包强制执行同一回放，失败时禁止部署。

## 文档入口

- [技术文档索引](docs/README.md)
- [当前工程 TODO](TODO.md)
- [现场 TODO](FIELD_TODO.md)
- [2026-11-28 工作日志](docs/worklogs/2026-11-28/README.md)
- [2026-11-29 工作日志](docs/worklogs/2026-11-29/README.md)
- [2026-11-30 工作日志](docs/worklogs/2026-11-30/README.md)
- [前半球厂家接近链路](docs/architecture/caller-prelock-v2.md)
- [几何路线只读审计](docs/architecture/geometric-route-audit.md)

