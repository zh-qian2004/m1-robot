# Dashboard：机器人状态与受控运动

Dashboard 汇总机器人 ROS 2 状态，提供状态页、传感器与音视频概览、运动和动作控制，以及呼叫者靠近任务的服务端入口。默认只监听机器人本机 `127.0.0.1:8080`；配置见 [`config/dashboard.json`](config/dashboard.json)。

## 功能

- 页面展示设备、传感器、头部、底盘和 Agent 状态；浏览器经 Dashboard 控制动作，不直接访问厂家接口。
- 向 Agent 提供动作能力表、方向移动、动作序列、上下底座与充电命令、停止和急停接口。Agent 按能力表与工具注册条件开放操作。
- 声源引导头部看向说话方向。声源是粗方向，不能单独确定人物或距离。
- 靠近链绑定本轮呼叫，使用厂家 `/audio_track/polar_target` 作为运动目标，优先执行厂家 FullPlan，并检查限时、丢目标和车轮停稳。
- 本地视觉与 2D LiDAR 联合测距保留为只读诊断。目标停止距离配置为 **0.50 米**，实际物理停止距离待实机验收。

网页中的相机画面和服务接口与 Agent 工具有各自的接入范围。Dashboard 将表情请求转发给机器人上的视觉服务。按用户指令可调用的能力见[Agent 功能清单](../docs/reference/agent-capabilities.md)。

主动靠近的实机验收条件见[工程 TODO](../TODO.md)。软件回放只验证代码链和停止条件；代码内部架构与仲裁机制见[Dashboard 与运动控制实现](../docs/architecture/dashboard-implementation.md)，业务链路见[靠近链说明](../docs/architecture/caller-prelock-v2.md)，历史细节见[原始 Dashboard 笔记](../docs/history/service-notes/dashboard-2026-12-06.md)。

## 本地开发

```powershell
python -m pip install -r dashboard/config/requirements.txt httpx pytest pytest-asyncio
python -m pytest dashboard/tests
```

离线 Agent/靠近全链回放在仓库根目录运行 `powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1`。更多入口见[开发指南](../docs/development.md)。

## 机器人部署

服务目录是 `/userdata/developer/dashboard/`。首次安装与源码更新后，按[机器人部署指南](../docs/deployment/robot.md)准备厂家 ROS 2 环境、Python 虚拟环境和脚本执行权限，再运行：

```sh
/userdata/developer/dashboard/scripts/run.sh
/userdata/developer/dashboard/scripts/status.sh
/userdata/developer/dashboard/scripts/stop.sh
```

远程访问可通过 SSH 将电脑的 `8080` 转发到机器人 `127.0.0.1:8080`。查看 `GET /api/health` 检查服务和 ROS 状态。
