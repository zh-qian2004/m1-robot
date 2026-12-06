# 端侧语音 Agent

本目录包含 M1 Agent 的语音接入、机器人工具、后台任务接入，以及端侧发布与守护脚本。`bundle/` 保存随仓库维护的 Qwen Audio Agent 运行时快照和机器人专用文件；来源见 [`SOURCE_PROVENANCE.json`](bundle/SOURCE_PROVENANCE.json)，构建时补丁在 `overlays/`。

## Agent 能力

- **运动与动作**：方向移动、身体和手臂动作、连续动作序列、上下底座及回充、靠近呼叫者、停止和急停。
- **语音交互**：发布包以“你好小麦”唤醒，支持连续对话、打断播报、休眠、音量控制和讲话原文查询。
- **声源与声纹**：声源方位查询、转头对象选择、按讲话轮次查询身份、姓名绑定和声纹档案管理。身份功能需要音频服务的识别模式和模型。
- **视觉感知**：人员检测结果、短时轨迹、二维位置及移动方向查询。
- **屏幕与绘图**：前台文字工具和后台生图、图片展示工具。当前仓库缺表情服务接口及默认字体，屏幕展示还需补齐这些依赖。
- **任务与日常助理**：网页检索、后台任务、时间、提醒、定时任务和命名清单。
- **设备状态**：硬件、传感器、运动和任务状态查询。

前台直接调用机器人工具，开放任务交给 Qwen Code 后台。启动器为后台注册 `m1-robot` 和 `m1-image` MCP。默认工具、可选功能与实现位置见[Agent 功能清单](../../docs/reference/agent-capabilities.md)。

新增 Agent 工具和资源时，参考[扩展 M1 能力](../../docs/guides/extend-m1.md)中的接入、测试和打包规则。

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

两个命令都会从当前工作区重新构建并回放。正式发布前先提交改动并确认工作区干净；脚本只记录 `sourceDirty`，不会拒绝未提交的改动。

`-CheckRemote` 读取并比较 Agent 清单，需通过输出的 `synchronized` / `differ` 判断是否一致，退出码 0 不代表同版或健康。`-Deploy` 在清单一致时直接返回，否则安装并激活新包。只有激活时启动检查失败，才尝试恢复旧活动版本并重启；共享脚本、配置、运行环境和其他服务不随之恢复。完整边界和手动操作见[版本核对与回退](../../docs/deployment/robot.md#核对版本与回退)。

该脚本仅发布 Agent；`audio_service`、`vision_service` 和 `dashboard` 独立部署。Agent 的启动检查验证 Gateway 和 Qwen 后端就绪，唤醒、视觉和运动功能需另外验收。

机器人端目录为 `/userdata/developer/audio-agent/`。常用状态和启停命令：

```sh
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
bash /userdata/developer/audio-agent/scripts/edge-service.sh stop
bash /userdata/developer/audio-agent/scripts/edge-service.sh start
```

更多历史发布版本、诊断及旧链路说明保留在[原始端侧笔记](../../docs/history/service-notes/audio-agent-edge-2026-12-06.md)。
