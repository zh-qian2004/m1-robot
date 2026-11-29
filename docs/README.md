# M1 技术文档索引

所有状态判断都以项目 Target 为准：**用户叫一声机器人，机器人能主动靠近用户。**

## 当前入口

- [工程 TODO](../TODO.md)：端到端关键路径、当前阻塞和下一步。
- [现场 TODO](../FIELD_TODO.md)：只列需要用户物理参与的工作。
- [Dashboard](../dashboard/README.md)：观测、关联、控制和安全门。
- [音频服务](../audio_service/README.md)：采集、讲话事件、声源方向和时序。
- [视觉服务](../vision_service/README.md)：人体检测、跟踪和采集时间。
- [端侧语音 Agent](../deploy/audio-agent-edge/README.md)：部署、守护和语音交互。

## 架构与验证

- [前半球呼叫者预锁、厂家执行与完整软件回放](architecture/caller-prelock-v2.md)
- [搜索链路提速与部署验证（2026-11-29）](../artifacts/search-latency-20261129/report.md)
- [装车后实机复测与厂家Stop头姿恢复（2026-11-29）](../artifacts/search-fastpath-live-20261129/report.md)
- [人物几何缓存、校准居中与厂家人脸polar诊断（2026-11-30）](../artifacts/person-geometry-live-20261129/report.md)
- [几何路线只读审计](architecture/geometric-route-audit.md)
- [控制接口清单](../control-interface-inventory.md)
- [运动控制集成](../motion-control-integration.md)
- [直接动作验证](../direct-action-validation.md)
- [厂商控制台 API 冒烟测试](../vendor-console-api-smoke-test.md)

上述 2026-11-09 文档保留其调查时点的原始事实；文件顶部的 2026-11-28 补充说明给出当前项目语义，不能用历史“接口可调用”替代当前安全验收。

## 工作日志

- [工作日志说明](worklogs/README.md)
- [2026-11-28](worklogs/2026-11-28/README.md)
- [2026-11-29](worklogs/2026-11-29/README.md)
- [2026-11-30](worklogs/2026-11-30/README.md)

## 历史记录

- `TODO_HISTORY_20261128.md`、`FIELD_TODO_HISTORY_20261128.md` 是重排 Target 前后的历史快照，不随当前状态改写。
- `artifacts/` 保存实验报告和原始证据；发布仓库只保留 Markdown 报告，录音、视频、运行数据和临时产物不提交。

