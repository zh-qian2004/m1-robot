# 文档导航

先看[仓库 README](../README.md)了解功能和使用方法。本目录将使用指南与按日期保留的历史证据分开；旧日志里的参数和部署命令不自动适用于新版本。

## 使用指南

| 需求 | 入口 |
| --- | --- |
| Agent 有哪些功能、哪些需要额外启用 | [Agent 功能清单](reference/agent-capabilities.md) |
| 本地环境、代码边界与测试 | [开发与验证](development.md) |
| 新增 Agent 工具或服务能力 | [扩展 M1 能力](guides/extend-m1.md) |
| 首次安装、服务顺序、Agent 发布与状态检查 | [机器人部署](deployment/robot.md) |
| USB ADB 认证、USB SSH、热点状态与安全切换 | [机器人 USB 接入](guides/robot-usb-adb-ssh-hotspot.md) |
| 开源发布前待核事项 | [对外发布检查](open-source-release.md) |
| 工程与现场任务 | [工程 TODO](../TODO.md)、[现场 TODO](../FIELD_TODO.md) |
| 视频演示流程 | [演示交互剧本](guides/demo-interaction-script.md) |

## 架构与接口

- [系统架构、代码边界与阅读导览](architecture/implementation-overview.md)：上游/自研/厂家代码边界、进程端口全景与端到端源码阅读路线。
- 自研模块实现详解：[端侧语音 Agent 接入层](architecture/edge-agent-implementation.md)、[音频服务](architecture/audio-service-implementation.md)、[视觉服务](architecture/vision-service-implementation.md)、[Dashboard 与运动控制](architecture/dashboard-implementation.md)。
- [Agent 交互与设计](architecture/agent-design.md)：tool calling 闭环、前后台分工、工具契约与执行反馈。
- [说话人身份与听取目标](architecture/speaker-identity-and-listening.md)：实时声纹门控、话轮身份、自动注册、唤醒和声源转头的边界。
- [前半球呼叫者靠近链路](architecture/caller-prelock-v2.md)：呼叫、搜索、厂家目标、FullPlan 和停止。
- [几何路线只读审计](architecture/geometric-route-audit.md)：历史后备方案，不是当前运动主链路。
- [控制接口清单](reference/control-interface-inventory.md)、[动作目录](reference/action-catalog.yaml)、[运动控制集成](reference/motion-control-integration.md)。
- [直接动作验证](reference/direct-action-validation.md)、[厂家控制台 API 调查](reference/vendor-console-api-smoke-test.md)。
- [厂家手册](reference/manual.pdf)：来源和再分发权仍待核，不应直接作为公开发布内容。

## 历史与实验结果

- [工作日志索引](worklogs/README.md)：按日期记录现场事实和工程进展。
- [实验报告索引](../artifacts/README.md)：按会话保存报告；原始音频、视频、日志与运行数据不进入 Git。
- [服务原始笔记](history/service-notes/README.md)：从旧服务 README 归档的长篇调查和部署记录。
- [历史交接与 TODO 快照](history/README.md)：仅供追溯，不用作当前操作说明。

