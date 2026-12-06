# M1 Robot

M1 Robot 是运行在 M1 机器人上的语音交互与机器人能力集成方案。本仓库包含端侧语音 Agent、音频服务、视觉服务、Dashboard，以及开发和部署工具，支持唤醒对话、声纹、屏幕与动作控制、主动靠近等功能。

## 功能

| 模块 | 功能 |
| --- | --- |
| 语音交互 | 本地唤醒与休眠、连续对话、唤醒时预连接音频输出、连接期间显示加载表情 |
| 音频服务 | 复用厂家 `media_audio` 采集与播放，提供讲话事件、音频流、TTS、声源线索和声纹识别/自动注册 |
| 屏幕与动作 | 表情、文字与图像显示，Dashboard 状态页，以及受控动作工具 |
| 声源跟随 | 交互时驱动头部看向声源；声源只用于引导搜索 |
| 主动靠近 | 绑定本轮呼叫、寻找呼叫者、使用厂家目标启动 FullPlan，并在超时、目标丢失等情况下停止 |

主动靠近属于**实验室 V2 功能**，适用单个静止呼叫者位于机器人前半球、场地平整空旷且机器人安装轮式底座的条件。厂家 `/audio_track/polar_target` 提供运动目标，本地视觉与 2D LiDAR 测距用于只读诊断。验收条件和待完成工作见 [工程 TODO](TODO.md)；软件回放不代替实机验收。

## 架构

系统在机器人端分为四个模块，底层设备能力由厂家接口提供：

| 模块 | 职责 |
| --- | --- |
| [端侧语音 Agent](deploy/audio-agent-edge/README.md) | 管理唤醒、休眠、对话与工具调用；连接语音模型，调用本机服务完成音频输入输出和机器人交互 |
| [音频服务](audio_service/README.md) | 通过厂家 `media_audio` 接入麦克风和扬声器，向 Agent 与 Dashboard 提供音频流、播放、声源和声纹接口 |
| [视觉服务](vision_service/README.md) | 接入厂家视觉结果，提供人员检测、短时轨迹、画面叠加和屏幕显示相关接口 |
| [Dashboard](dashboard/README.md) | 汇总设备与服务状态，提供网页和受控动作入口；通过本机服务及厂家 ROS 2 接口执行机器人控制 |

模块之间主要使用机器人本机的 HTTP/WebSocket 接口通信；硬件采集、显示与运动经厂家接口接入。端侧发布包从本仓库组装，所含 Qwen Audio Agent 运行时的来源记录在 [`SOURCE_PROVENANCE.json`](deploy/audio-agent-edge/bundle/SOURCE_PROVENANCE.json)。主动靠近的具体调用链见[靠近链说明](docs/architecture/caller-prelock-v2.md)。

## 快速开始

在 Windows PowerShell、Node.js 22.22.2+ 和 Python 3.10+ 环境中，从仓库根目录运行离线构建与回放：

```powershell
python -m pip install -r dashboard/config/requirements.txt httpx
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

该命令只在本地组装发布包、检查文件哈希并回放靠近软件链；不连接机器人、不录音或播放音频。产物写入忽略版本控制的 `deploy/audio-agent-edge/.sync-work/`。开发环境、各服务测试和代码边界见 [开发指南](docs/development.md)。

## 部署

目标设备需具备厂家 ROS 2 中间件、`media_audio`、Python/Node 运行时和仅保存在机器人上的模型凭据。先按 [机器人部署指南](docs/deployment/robot.md) 安装并检查音频服务、视觉服务和 Dashboard，再发布端侧 Agent：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

`-CheckRemote` 只比较版本，`-Deploy` 安装并切换 Agent 发布包；该脚本不部署另外三个服务。首次安装、凭据路径、服务启停和回退步骤均在部署指南中。

## 文档与贡献

- [文档导航](docs/README.md)：开发、部署、架构及接口资料。
- [实验报告](artifacts/README.md)：按主题索引的诊断与实机证据。
- [工作日志](docs/worklogs/README.md)：按日期保存的历史记录。
- [贡献指南](CONTRIBUTING.md)：开发流程与 PR 要求。

## 许可证

项目使用 [Apache-2.0](LICENSE)。第三方声明见 [NOTICE](NOTICE)。仓库公开前的资料和许可核查见 [发布检查](docs/open-source-release.md)。
