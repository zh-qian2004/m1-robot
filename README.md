# M1 Robot

M1 Robot 是运行在 M1 机器人上的端侧 Agent，提供语音对话、运动与动作控制、人员定位、声源与声纹交互、绘图和日常助理工具。本仓库包含 Agent 运行时、音频服务、视觉服务、Dashboard，以及开发和部署工具。

唤醒检测和设备接入在机器人上运行，实时对话与后台任务由当前部署配置连接的模型服务处理。

## 功能

### 语音

- **唤醒与对话**：“你好小麦”本地唤醒，连续对话、插话打断、语音休眠和自动待机。
- **音量与讲话记录**：调整音量，查询最近或指定轮次的讲话原文。
- **声源与声纹**：查询声音方向、自动朝声源转头，按已登记姓名选择转头对象；查询说话人身份、绑定姓名和管理声纹档案。

声纹身份能力需要启用识别模式并部署模型；仓库默认输入模式仅提供讲话时序。

### 视频

- **人员感知**：读取视觉检测结果，获取视野内人员的二维位置、短时跟踪编号和移动方向。
- **视觉状态查询**：检查视觉服务、检测模型和结果流是否可用。

当前 Agent 通过工具读取结构化人员结果；摄像头截图、通用看图问答、OCR 和连续视频理解尚未接入。

### 运动

- **移动与身体动作**：前进、后退、左右平移和转向，挥手、弯腰及头部、手臂复位。
- **动作序列**：按用户指定的顺序执行多个动作，前一步确认完成后再继续。
- **底座与充电**：上下底座、回充和离开充电桩。
- **靠近与停止**：响应“过来 / 靠近我”，查询运动进度和结果，执行停止与急停。

实际动作随 Dashboard 能力表和机器人状态开放。主动靠近 V2 的前左、正前、前右实机验收仍待完成。

### 其他交互

- **屏幕与绘图**：按描述生成并保存图片，提供文字显示、图片上屏及重新展示工具。
- **信息与日常助理**：网页搜索、网址阅读、时间查询、提醒、定时任务，以及购物和待办清单。
- **后台任务管理**：启动开放任务，查询进度、补充要求或取消任务，执行期间仍可继续对话。
- **设备状态查询**：查询电量、姿态、传感器、故障、底座和充电状态。

当前屏幕展示链路还需补齐表情服务接口和文字字体。各板块的完整工具、启用条件和接入状态见[Agent 功能清单](docs/reference/agent-capabilities.md)。

## Agent 设计思想

M1 通过 **tool calling 将自然对话连接到机器人能力**：模型理解用户意图，选择当前可用的工具并给出结构化参数；端侧工具调用本机服务执行，将真实结果返回模型，作为继续行动或回答的依据。普通聊天直接回应，需要设备状态或现实动作时使用工具。

- **前台保持实时交互，后台处理开放任务。** 查询状态、单次动作和明确的靠近请求走前台工具；需要多步推理或持续观察的目标交给后台 Agent，用户仍可继续交谈、查询进度、补充要求或取消任务。
- **模型选择能力，程序约束执行。** 工具描述说明用途与参数，执行层核对动作准入、设备状态和时限；有顺序的动作交给序列控制器，靠近的跟踪与规划优先复用厂家能力。
- **按执行事实反馈。** 工具受理、动作进行中和完成分别表示；物理动作完成依据任务状态和观测结果。明显可见的成功动作可以安静执行，失败和需要等待的情况简短说明。
- **对话、后台任务与运动分别管理。** 打断播报、取消后台任务和停止机器人各有入口；停止与急停保留在实时前台，不等待后台规划。

完整的交互流程、工具契约、专用靠近路径及当前实现限制见[Agent 交互与设计](docs/architecture/agent-design.md)。

## 架构

系统在机器人端分为四个模块，底层设备能力由厂家接口提供：

| 模块 | 职责 |
| --- | --- |
| [端侧语音 Agent](deploy/audio-agent-edge/README.md) | 管理唤醒、休眠、对话与工具调用；连接语音模型，调用本机服务完成音频输入输出和机器人交互 |
| [音频服务](audio_service/README.md) | 通过厂家 `media_audio` 接入麦克风和扬声器，向 Agent 与 Dashboard 提供音频流、播放、声源和声纹接口 |
| [视觉服务](vision_service/README.md) | 接入厂家视觉结果，提供人员检测、短时轨迹和画面叠加数据 |
| [Dashboard](dashboard/README.md) | 汇总设备与服务状态，提供网页和受控动作入口；通过本机服务及厂家 ROS 2 接口执行机器人控制 |

模块之间主要使用机器人本机的 HTTP/WebSocket 接口通信；硬件采集、显示与运动经厂家接口接入。端侧发布包从本仓库组装，所含 Qwen Audio Agent 运行时的来源记录在 [`SOURCE_PROVENANCE.json`](deploy/audio-agent-edge/bundle/SOURCE_PROVENANCE.json)。上游复用、自研代码边界、端口拓扑与源码阅读路线见[系统架构与代码导览](docs/architecture/implementation-overview.md)，主动靠近的具体调用链见[靠近链说明](docs/architecture/caller-prelock-v2.md)。

## 本地验证

使用 Git、Windows PowerShell、`tar.exe`、Node.js 22.22.2 或更新版本以及 Python 3.10–3.12。从仓库根目录创建虚拟环境，运行不依赖机器人的 Agent 构建与软件回放：

```powershell
python -m venv .test-venv
.\.test-venv\Scripts\python.exe -m pip install -r dashboard/config/requirements.txt httpx pytest pytest-asyncio
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

该脚本组装发布包、校验文件哈希并回放模拟的机器人交互，不连接机器人，也不录音或播放音频。产物保存在 `deploy/audio-agent-edge/.sync-work/`，终端打印 `Offline approach integration passed` 后可查看回放报告。其他测试和依赖见[开发指南](docs/development.md)。

## 版本管理与发布

**源码用 Git 提交追溯，机器人上的四个模块分别部署、分别记录版本。**发布顺序为：提交改动 → 确认 `git status --short` 无输出 → 记录 `git rev-parse HEAD` → 离线验证 → 部署各模块 → 检查健康和功能 → 保存部署记录。跨模块升级时，从同一提交构建需要更新的模块，未更新模块保留其实际版本记录。

注意两种打包方式的区别：Agent 读取**当前工作区文件**，三个 Python 服务通过 `git archive HEAD` 读取**已提交文件**。Agent 脚本允许工作区有改动，只在清单中标记 `sourceDirty=true`；此时仅凭提交号无法重建该包。因此正式发布应先提交改动，再从干净工作区构建。

| 模块 | 打包与部署 | 如何识别当前版本 |
| --- | --- | --- |
| 端侧语音 Agent | `sync-edge.ps1` 组装到独立发布目录，再切换活动版本 | `run/active-release` 保存发布名；对应 `release-manifest.json` 保存源码提交、工作区改动标志和包内容哈希 |
| 音频服务、视觉服务、Dashboard | 分别用 `git archive HEAD <模块>` 打包，解压到固定服务目录并独立启停 | 暂无自动版本记录；部署者记录各模块所用提交、运行配置与验证结果 |

`-CheckRemote` 只比较 Agent 本地构建与远端清单，需阅读输出判断是否一致；它不检查其他模块或服务健康。Agent 激活时启动检查失败，会尝试切回旧包并重启；共享控制脚本、配置、运行环境和其他服务不随之回退。升级前需保存这些内容的可恢复副本，详见[版本核对、回退与部署记录](docs/deployment/robot.md#核对版本与回退)。

这里的“发布”指部署到机器人；脚本不会创建 Git tag 或 GitHub Release。[对外发布检查](docs/open-source-release.md)单独记录开源准备事项。凭据、日志、录音、声纹档案和构建产物不进入 Git。

## 部署到机器人

目标设备需要厂家 ROS 2 中间件、`media_audio`、Python/Node 运行时及保存在机器人上的模型凭据。先按[机器人部署指南](docs/deployment/robot.md)安装和检查三个 Python 服务，再比较并发布 Agent：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

`-CheckRemote` 只读比较，`-Deploy` 上传、校验、安装并切换 Agent 发布包；两者都不部署音频服务、视觉服务和 Dashboard。服务目录、首次安装、凭据、启动顺序与健康检查见部署指南。软件回放不代替主动靠近的实机验收。

## 文档

- [文档导航](docs/README.md)：开发、部署、架构及接口资料。
- [系统架构、代码边界与阅读导览](docs/architecture/implementation-overview.md)：上游/自研/厂家来源划分、进程端口全景与四大自研模块实现详解。
- [Agent 交互与设计](docs/architecture/agent-design.md)：tool calling 闭环、前后台分工和执行反馈。
- [Agent 功能清单](docs/reference/agent-capabilities.md)：按语音、视频、运动、其他交互列出工具和启用条件。
- [扩展 M1 能力](docs/guides/extend-m1.md)：从新增只读工具到验证发布包。
- [实验报告](artifacts/README.md)：按主题索引的诊断与实机证据。
- [工作日志](docs/worklogs/README.md)：按日期保存的历史记录。

## 许可证

项目使用 [Apache-2.0](LICENSE)。第三方声明见 [NOTICE](NOTICE)。仓库公开前的资料和许可核查见 [发布检查](docs/open-source-release.md)。
