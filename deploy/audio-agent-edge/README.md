# 端侧语音 Agent

本目录包含 M1 的语音 Agent 接入、屏幕表情/文字交互、声纹工具、动作工具、靠近任务入口，以及端侧发布与守护脚本。`bundle/` 保存随仓库维护的 Qwen Audio Agent 运行时快照和机器人专用文件；来源见 [`SOURCE_PROVENANCE.json`](bundle/SOURCE_PROVENANCE.json)，构建时补丁在 `overlays/`。

## 本地构建与验证

在仓库根目录运行以下命令。默认不连接机器人，也不采集或播放音频：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

脚本依次组装发布包、应用补丁、校验文件哈希、运行软件链回放，并把包和报告放入忽略目录 `.sync-work/`。离线回放使用模拟传感器与厂家反馈，不能证明 V2 实机到达。依赖和单项测试见[开发指南](../../docs/development.md)。

## 远程比较与部署

三项服务和端侧 Node 运行时已按[机器人部署指南](../../docs/deployment/robot.md)准备好后，从仓库根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

`-CheckRemote` 只比较当前包与机器人版本；`-Deploy` 安装新版本并切换，失败时由安装/激活脚本恢复上一版本。该脚本仅发布 Agent；`audio_service`、`vision_service` 和 `dashboard` 独立部署。

机器人端目录为 `/userdata/developer/audio-agent/`。常用状态和启停命令：

```sh
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
bash /userdata/developer/audio-agent/scripts/edge-service.sh stop
bash /userdata/developer/audio-agent/scripts/edge-service.sh start
```

更多历史发布版本、诊断及旧链路说明保留在[原始端侧笔记](../../docs/history/service-notes/audio-agent-edge-2026-12-06.md)。
