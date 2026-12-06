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

## 如何做功能模块开发

这里的“模块”指一项可以独立设计和验证的机器人能力，例如音量控制、声纹、显示或靠近；它可能跨越上面的几个运行服务。开发者应让功能逻辑留在自己的文件里，通过明确的工具和本机 API 与系统连接，而不是把功能直接堆进 Agent 启动文件或 Dashboard 路由文件。

**新增一项能力的路径：**

1. 定义用户如何触发、输入和结果是什么；涉及设备动作时还要定义权限、超时、取消、停止和失败反馈。先核对厂家是否已有可复用能力。
2. 如果现有本机 API 足够，在 [`features/`](deploy/audio-agent-edge/bundle/examples/m1-robot/features/index.mjs) 下为 Agent 编写独立功能文件。文件导出工厂函数，返回功能 `id` 和工具的 `name`、`description`、`inputSchema`、`run(args)`；在 `features/index.mjs` 显式注册。注册后，前台语音 Agent 和后台 MCP 都会通过同一入口取得工具定义与处理函数。[音量功能](deploy/audio-agent-edge/bundle/examples/m1-robot/features/volume.mjs)是最小示例。
3. 如果需要新的传感器或硬件操作，先在对应本机服务中封装厂家接口，再暴露稳定的 HTTP/WebSocket API，由功能模块调用。运动命令仍经 Dashboard 做受控执行和停止；不要让 Agent 工具直接绕过它操作底盘。
4. 为功能文件及其 API 边界写测试；涉及多个服务时，在同一个 PR 中更新接口两端和测试。最后运行离线发布回放，实机行为另用现场证据验收。

| 新能力需要什么 | 主要改动入口 |
| --- | --- |
| 调用已有机器人 API 的新语音工具 | `features/<功能>.mjs`、`features/index.mjs`、`deploy/audio-agent-edge/test/` |
| 新的音频、视觉或运动底层能力 | 对应服务中的独立实现和 API；Agent 功能文件只调用该 API |
| 新的网页交互 | `dashboard/static/`，通过 Dashboard API 访问机器人状态和动作 |
| 只调整说话方式或工具使用规则 | `profile/ASSISTANT.md` 与相应的交互测试 |

目前这个注册表是**显式注册**，并非把文件放进目录就会自动加载的插件系统；已有部分工具还留在 `robot-tools.mjs`，会逐步按功能迁出。功能模块随所属服务或 Agent 发布包一起部署，尚不能单独热插拔或独立回退。端侧 `bundle/server/`、`bundle/shared/` 等目录是 Qwen Audio Agent 运行时快照；机器人功能优先写在 `examples/m1-robot/`，修改运行时则需说明上游来源和补丁。详细约定见[开发指南](docs/development.md)。

### 本地快速开始

推荐 Windows PowerShell、Node.js 22.22.2+ 和 Python 3.10+。从仓库根目录创建虚拟环境，先运行不依赖机器人的 Agent 构建与软件回放：

```powershell
python -m venv .test-venv
.\.test-venv\Scripts\python.exe -m pip install -r dashboard/config/requirements.txt httpx pytest pytest-asyncio
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

该脚本组装发布包、校验文件哈希并回放模拟的机器人交互，不连接机器人，也不录音或播放音频；产物保存在忽略版本控制的 `deploy/audio-agent-edge/.sync-work/`。开发某个 Python 服务时，再安装其 `config/requirements.txt`，单独运行该服务的测试，例如：

```powershell
.\.test-venv\Scripts\python.exe -m pip install -r audio_service/config/requirements.txt
.\.test-venv\Scripts\python.exe -m pytest audio_service/tests
```

视觉服务和 Dashboard 分别运行 `vision_service/tests`、`dashboard/tests`；三个测试目录不要合并到同一次 pytest 收集中，以免同名 Python 模块冲突。Agent 的单项测试命令见[开发指南](docs/development.md)。提交 PR 前按[贡献指南](CONTRIBUTING.md)说明改动范围、验证结果和实机证据。

## 版本管理与发布

**Git 仓库是源码版本来源，机器人不是开发工作区。**建议从干净提交构建，记录 `git rev-parse HEAD`；凭据、日志、录音、声纹档案和构建产物不进入 Git。机器人上的版本管理因模块而异：

| 模块 | 机器人端方式 | 版本识别与回退 |
| --- | --- | --- |
| 端侧语音 Agent | `sync-edge.ps1` 从本仓库组装发布包，安装到 `/userdata/developer/audio-agent/releases/<发布名>/`，再切换活动版本 | `release-manifest.json` 记录源码提交、工作区是否干净、Qwen 上游提交及逐文件 SHA-256；`run/active-release` 指向活动版本。激活失败会恢复上一版本，也可重新激活仍保留的旧版本 |
| 音频服务、视觉服务、Dashboard | 从同一个 Git 提交分别用 `git archive HEAD <模块>` 打包，解压到各自固定服务目录并独立启停 | 当前没有自动发布号、活动版本指针或自动回退；部署者需记录所用提交，并在升级前保留可恢复的旧文件与运行配置 |

Agent 发布名包含 UTC 时间、源码提交短哈希和发布内容哈希。`-CheckRemote` 比较**Agent** 本地构建与机器人活动包的提交及内容哈希；它不能检查另外三个服务是否同版。跨模块升级时，按同一提交构建各模块，分别检查服务健康，再记录实际部署的提交。完整步骤和 Agent 手动回退命令见[机器人部署指南](docs/deployment/robot.md)。

## 部署到机器人

目标设备需要厂家 ROS 2 中间件、`media_audio`、Python/Node 运行时及保存在机器人上的模型凭据。先按[机器人部署指南](docs/deployment/robot.md)安装和检查三个 Python 服务，再比较并发布 Agent：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

`-CheckRemote` 只读比较，`-Deploy` 上传、校验、安装并切换 Agent 发布包；两者都不部署音频服务、视觉服务和 Dashboard。服务目录、首次安装、凭据、启动顺序与健康检查见部署指南。软件回放不代替主动靠近的实机验收。

## 文档与贡献

- [文档导航](docs/README.md)：开发、部署、架构及接口资料。
- [实验报告](artifacts/README.md)：按主题索引的诊断与实机证据。
- [工作日志](docs/worklogs/README.md)：按日期保存的历史记录。
- [贡献指南](CONTRIBUTING.md)：开发流程与 PR 要求。

## 许可证

项目使用 [Apache-2.0](LICENSE)。第三方声明见 [NOTICE](NOTICE)。仓库公开前的资料和许可核查见 [发布检查](docs/open-source-release.md)。
