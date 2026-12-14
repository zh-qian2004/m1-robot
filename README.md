# M1 Robot

M1 Robot 基于 Qwen Audio Agent，将语音对话接入机器人的感知、运动和头部屏幕。用户可以用“你好小麦”唤醒机器人，再说“过来”发起靠近任务。唤醒和设备控制在机器人上运行，实时对话、后台任务和生图使用配置的模型服务。

## 功能

<table rules="groups">
  <thead>
    <tr>
      <th scope="col">大类</th>
      <th scope="col">功能</th>
      <th scope="col">具体描述</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th scope="rowgroup" rowspan="13" valign="middle" style="vertical-align: middle !important;">语音</th>
      <td>本地唤醒</td>
      <td>说“你好小麦”，在机器人本地检测唤醒词。</td>
    </tr>
    <tr>
      <td>实时对话</td>
      <td>唤醒后可连续交谈。</td>
    </tr>
    <tr>
      <td>播报打断</td>
      <td>在机器人说话时插话，打断当前播报。</td>
    </tr>
    <tr>
      <td>语音休眠</td>
      <td>说“进入休眠”暂停语音交互。空闲时也会自动待机。</td>
    </tr>
    <tr>
      <td>音量调节</td>
      <td>按指令调整扬声器音量，范围为 0–60%。</td>
    </tr>
    <tr>
      <td>原话查询</td>
      <td>查询最近或指定轮次的讲话内容，需要该轮有有效转写。</td>
    </tr>
    <tr>
      <td>声源方位查询</td>
      <td>查询最近可靠声源相对机器人正前方的方向。</td>
    </tr>
    <tr>
      <td>自动朝声源转头</td>
      <td>机器人根据可用的声源方向转头。</td>
    </tr>
    <tr>
      <td>只听并面向指定说话人</td>
      <td>可按已登记姓名设置统一目标，例如“只听小张说话”。目标本人的语音可进入对话并驱动声源转头，也可查询或清空当前目标。</td>
    </tr>
    <tr>
      <td>说话人身份查询</td>
      <td>查询当前或指定轮次的发言者，根据已核验的声纹结果确认姓名。</td>
    </tr>
    <tr>
      <td>姓名绑定</td>
      <td>可将本人自报的姓名与对应轮次的声纹关联。需要启用身份识别。</td>
    </tr>
    <tr>
      <td>声纹档案管理</td>
      <td>启用身份识别并部署模型后，可登记、取消登记、列出或删除声纹档案。</td>
    </tr>
    <tr>
      <td>文字播报（Dashboard）</td>
      <td>在 Dashboard 网页输入文字，由机器人扬声器播报。</td>
    </tr>
  </tbody>
  <tbody>
    <tr>
      <th scope="rowgroup" rowspan="4" valign="middle" style="vertical-align: middle !important; border-top: 2px solid currentColor !important;">视频</th>
      <td style="border-top: 2px solid currentColor !important;">人员检测</td>
      <td style="border-top: 2px solid currentColor !important;">查询摄像头视野内是否有人，以及人员在画面中的二维位置。</td>
    </tr>
    <tr>
      <td>人员跟踪</td>
      <td>查询短时轨迹编号、跟踪状态和移动方向。</td>
    </tr>
    <tr>
      <td>视觉状态查询</td>
      <td>查询视觉服务、检测模型和结果流的状态。</td>
    </tr>
    <tr>
      <td>相机画面（Dashboard）</td>
      <td>在 Dashboard 网页查看机器人相机画面。</td>
    </tr>
  </tbody>
  <tbody>
    <tr>
      <th scope="rowgroup" rowspan="14" valign="middle" style="vertical-align: middle !important; border-top: 2px solid currentColor !important;">运动</th>
      <td style="border-top: 2px solid currentColor !important;">语音召唤</td>
      <td style="border-top: 2px solid currentColor !important;">唤醒后说“过来”或“靠近我”，发起靠近呼叫者的任务。</td>
    </tr>
    <tr>
      <td>召唤结果反馈</td>
      <td>任务结束后反馈到达或中断结果。到达与停稳分别依据执行状态确认。</td>
    </tr>
    <tr>
      <td>方向移动</td>
      <td>按指令前进、后退、左右平移或转向。可用方向取决于机器人当前状态。</td>
    </tr>
    <tr>
      <td>按距离移动</td>
      <td>可以说“前进半米”或指定后退距离。按轮里程增量停止，实际距离仍待实车标定。</td>
    </tr>
    <tr>
      <td>身体动作</td>
      <td>执行挥手、弯腰、直腰、抬头和头部或手臂复位等预编排动作。</td>
    </tr>
    <tr>
      <td>动作序列</td>
      <td>支持“先挥手，再把手臂复位”等组合指令。确认前一步完成后再执行下一步。</td>
    </tr>
    <tr>
      <td>可用动作查询</td>
      <td>问“你现在能做哪些动作”查看当前动作目录。具体执行需满足设备状态与动作准入条件。</td>
    </tr>
    <tr>
      <td>上下轮式底座</td>
      <td>用“上车”或“下车”指令控制机器人上下轮式底座。</td>
    </tr>
    <tr>
      <td>返回充电桩</td>
      <td>在轮式底座上发起厂家回充流程。</td>
    </tr>
    <tr>
      <td>离开充电桩</td>
      <td>按指令驱动轮式底座离桩。</td>
    </tr>
    <tr>
      <td>运动状态查询</td>
      <td>查询移动、动作序列和召唤任务的进度与执行结果。</td>
    </tr>
    <tr>
      <td>停止运动</td>
      <td>说“停下”或“别动”，请求停止当前运动。</td>
    </tr>
    <tr>
      <td>紧急停止</td>
      <td>说“紧急停止”，触发机器人的急停入口。</td>
    </tr>
    <tr>
      <td>厂家头部追踪（Dashboard）</td>
      <td>在 Dashboard 网页开启、关闭或暂停厂家头部目标追踪。</td>
    </tr>
  </tbody>
  <tbody>
    <tr>
      <th scope="rowgroup" rowspan="17" valign="middle" style="vertical-align: middle !important; border-top: 2px solid currentColor !important;">其他交互</th>
      <td style="border-top: 2px solid currentColor !important;">状态表情</td>
      <td style="border-top: 2px solid currentColor !important;">头部屏幕随聆听、思考、说话和休眠状态自动切换。</td>
    </tr>
    <tr>
      <td>对话表情</td>
      <td>配置表情决策模型后，机器人可根据对话内容选择开心、惊讶等表情。</td>
    </tr>
    <tr>
      <td>文字上屏</td>
      <td>把指定文字显示在头部屏幕上，可指定显示时长、字号和颜色。</td>
    </tr>
    <tr>
      <td>图片生成</td>
      <td>按描述生成并保存图片，可选择生成后上屏或仅保存。</td>
    </tr>
    <tr>
      <td>图片展示</td>
      <td>将此前生成的图片重新显示到头部屏幕。</td>
    </tr>
    <tr>
      <td>网页搜索</td>
      <td>按问题检索公开网页资料。</td>
    </tr>
    <tr>
      <td>网页阅读</td>
      <td>读取用户指定的公开网页正文。</td>
    </tr>
    <tr>
      <td>时间查询</td>
      <td>根据本地时区回答时间、日期和星期。</td>
    </tr>
    <tr>
      <td>到点提醒</td>
      <td>创建单次或重复提醒，到点播报指定内容。</td>
    </tr>
    <tr>
      <td>定时执行任务</td>
      <td>到指定时间由已配置的后台 Agent 执行任务，并反馈结果。</td>
    </tr>
    <tr>
      <td>清单管理</td>
      <td>添加、查看和删除购物或待办清单条目。</td>
    </tr>
    <tr>
      <td>启动后台任务</td>
      <td>将多步骤或开放目标交给后台 Agent，用户可以继续对话。</td>
    </tr>
    <tr>
      <td>查询后台任务</td>
      <td>查询后台任务的进度和结果。</td>
    </tr>
    <tr>
      <td>调整后台任务</td>
      <td>给已有后台任务补充要求或修改目标。</td>
    </tr>
    <tr>
      <td>取消后台任务</td>
      <td>取消指定后台任务。运动停止使用单独的停止入口。</td>
    </tr>
    <tr>
      <td>设备状态查询</td>
      <td>查询电量、姿态、传感器及故障状态。</td>
    </tr>
    <tr>
      <td>轮式底座状态查询</td>
      <td>查询装车情况、轮速、里程和充电状态。</td>
    </tr>
  </tbody>
</table>

Agent 的视频工具读取结构化人员结果。实际可用动作由 Dashboard 能力表和设备状态决定。[完整功能与启用条件](docs/reference/agent-capabilities.md)

召唤 V2 面向机器人前半球内的单名静止呼叫者，目标停止距离为 **0.50 米**。前左、正前和前右的端到端实机验收仍待完成。[主动靠近链路](docs/architecture/caller-prelock-v2.md)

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
