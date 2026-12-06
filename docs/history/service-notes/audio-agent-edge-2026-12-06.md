# M1 Audio Agent 端侧基础设施

> 历史快照（2026-12-06 整理前）。当前使用方式见 [端侧 Agent README](../../../deploy/audio-agent-edge/README.md)。下文按日期记录的状态和参数不自动适用于当前版本。

> **当前入口（2026-12-06）：** 端侧发布从本仓库 `bundle/` 组装；离线构建命令见下文“云端源码与端侧版本同步”。当前运动目标由厂家 `/audio_track/polar_target` 提供，FullPlan 为第一执行路线，停止目标为 0.50 米。以下按日期保留的部署记录反映当时状态，不作为当前参数或源码归属说明。

> **2026-11-29 前半球 V2：** 正前方 1.5 秒固定前进仅作为已通过的历史基线，不再是 `m1_approach_caller` 的默认实现。当前工具精确绑定本轮 utterance，调用 Dashboard 的无底盘预锁，并在缺少可信方向或人员一致性时保持停止；预锁通过后启动厂家 FullPlan 仍是下一阶段。

> **发布依赖：** 端侧 bundle 必须包含 `sherpa-onnx 1.13.8`；缺失时 Agent 主体仍显示在线，但唤醒模块会进入 `error`，无法响应“你好小麦”。发布还会包含 `examples/m1-robot/*.py`，避免屏幕文字 worker 被遗漏。

## 连续数字串识别（2026-11-13）

发布版本 `edge-20261113-070637-fa27703-8e101f46`：数数记录支持 ASR 合并的连续
数字串，包括 `1234`、`1234567891011121314`、全角数字及倒数。严格按相邻整数
还原并返回 start/end/step/count，原始转写保持原样；普通手机号、日期和不完整序列
不会被直接还原成连续计数。

数字串和问题出现在同一句时，允许查询该轮已有的数字证据，避免回退到上一轮较短
的计数。近期日志中的两条失败记录回放已分别返回 4 和 14。本机 42 项相关测试通过。

## 轮次证据与身份交互更新（2026-11-13）

已发布 `edge-20261113-063925-fa27703-cb7e53e1`，以机器人当时实际运行的
`edge-20261113-060149-fa27703-ebacf8b4` 为基底，仅叠加本次轮次证据修复。
声纹继续在后台运行，正常聊天不主动注入身份；常见身份、分数及历史原话问题通过
工具查询。语音输出端会等待该轮所需工具结果，并阻止缺少工具证据的直接姓名或
数数回答进入播放与会话记录；每轮最多请求一次工具纠正。

`m1_get_speaker` 增加 `last_query` 和 `subject=counting`，unknown 结果保留同一片段的
匹配分数与阈值；分数追问保持上次目标轮次。新增只读 `m1_get_utterance` 查询原话和
转写有效性。无效转写保留独立轮次记录，内容缺失与声纹识别分别处理。近两分钟内的
数数查询优先暴露较新的长段转写缺口，避免套用昨天的数字。

本机相关语音与工具回归 131 项通过，最终发布包 19 项定向测试在本机与机器人上
均通过。发布成功并恢复模型连接，真人换人、数数与连续分数追问仍待现场复测。

## 开机自启与自动恢复（2026-11-13）

当前机器人地址为 `192.168.137.235`。已将 Agent 接入
`/etc/init.d/S99auto_startup → /userdata/startup.sh`，在音频输入、播放、视觉和
Dashboard 启动后启动 `scripts/edge-supervisor.py`。守护进程使用系统 Python 标准库，
等待 8091、8093、8080 健康和 DashScope 网络可达后，读取 `run/active-release`
启动当前发布版本；失败按 5～60 秒退避重试。

运行中每 15 秒检查 Gateway、后台模型和麦克风消费者，连续四次检查失败后重启；
主进程退出则自动清理本次开机、已验证归属的旧进程组后重新启动。`flock` 防止重复
守护和并发控制；开机入口也改为文件锁，突然断电不会留下阻挡下次启动的目录锁。

日常管理：

```sh
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
bash /userdata/developer/audio-agent/scripts/edge-service.sh supervise-status
bash /userdata/developer/audio-agent/scripts/edge-service.sh stop
bash /userdata/developer/audio-agent/scripts/edge-service.sh start
```

`stop` 保持手动停止，不会被守护进程立即拉起；`start` 恢复运行，下一次开机也会
自动恢复。发布脚本的 stop/start 流程继续有效。日志分别位于
`logs/supervisor.log` 和 `logs/agent.log`；安装前的启动脚本及旧控制脚本备份于
`backups/autostart-*`。7 项健康与重试测试通过；已实测重复开机入口保持单实例、
强制结束启动器后自动清理子进程并恢复、手动停止后保持 paused。尚未进行真实断电
重启验收；通过执行相同开机入口验证。

以下为此前部署记录，其中“未配置开机自启”描述的是 2026-11-12 的历史状态。

2026-11-12 已在机器人 `root@192.168.137.132` 准备独立目录：

```text
/userdata/developer/audio-agent/
├── config/       # 未来的配置及密钥，权限 700
├── data/         # 会话与持久数据，权限 700
├── logs/
├── releases/     # 待部署的应用版本
├── run/          # PID 等运行状态，权限 700
└── runtime/
    ├── node -> node-v22.22.2-linux-arm64
    └── node-v22.22.2-linux-arm64/
```

Node.js v22.22.2 从官方 `nodejs.org/dist/v22.22.2/` 获取，其 ARM64 压缩包 SHA-256 为
`e9e1930fd321a470e29bb68f30318bf58e3ecb4acb4f1533fb19c58328a091fe`，
与机器人上下载包的校验值一致。Node 和 npm 均已在 Buildroot aarch64 上启动。
当前独立目录占用约 230 MB，包含 30 MB 下载包。

运行 npm 前应设置：

```sh
export PATH=/userdata/developer/audio-agent/runtime/node/bin:$PATH
```

只读冒烟脚本 `smoke.mjs` 已复制到端侧 `scripts/`，运行结果：四个本地服务均返回
HTTP 200，DashScope HTTPS 握手成功（根路径返回 HTTP 404，属预期）。首次检查
Dashboard 曾短暂超时，重试成功。随后端侧 Gateway、Connector 和 Qwen Code
后台已常驻运行；`/userdata/startup.sh` 尚未修改，因此重启后不会自动启动端侧 Agent。

初始候选版本部署在 `releases/candidate-20261112/`。源码和 WebUI 由此目录的
`source-v4.tar.gz` 归档，SHA-256 为
`d66f05d9e5a383c4312eaad1a0b711d94fd959faf6222150c5155c1ce89daf27`。
`npm ci --omit=dev --ignore-scripts` 在端侧安装了 181 个包；整个候选目录约 72 MB。
CLI 帮助、端侧配置 dry-run、入口语法检查和顶层依赖检查均通过。隔离配置使用
`127.0.0.1:18889` 和独立客户端 ID。

后续获得明确授权后，实时模型参数已放在端侧权限 600 的 `config/edge-credentials.env`。
隔离端口 `18889` 的 Gateway 返回 `/readyz: ready`，前台识别为
Qwen Audio 3.1 Realtime Flash。Qwen Code 0.27.2 安装在 `runtime/`，原生 ACP
握手成功。其默认启动会尝试写只读的 `/root/.qwen`，因此通过
`scripts/qwen-bare.sh` 附加 `--bare`。Gateway 后台健康状态随即变为 `ready`，
模型为 `qwen3.8-flash`，M1 MCP 工具枚举测试通过。

本机 `DASHSCOPE_API_KEY` 迁移后对文本模型返回 401；经单独授权，已部署的
`QWEN_AUDIO_REALTIME_API_KEY` 用于 Qwen Code 文本模型测试，成功返回
`EDGE_BACKEND_OK`，工具调用次数为 0。凭据文件由 PowerShell 管道传输时带 CRLF，
脚本读取时会去除回车。

`scripts/edge-run.sh` 是完整端侧启动入口，使用独立 Gateway 端口 `18889`
和独立 Connector ID，并显式选择 Qwen Code 后台。`edge-preflight.mjs` 在音频输入
已有其他 Agent 的 `ws-input-` 消费者时拒绝启动；机器人的
`session-speaker_identity-` 订阅不影响启动。`scripts/edge-service.sh` 提供
`start|status|stop`，只管理自身 PID；`edge-health.mjs` 同时要求 Gateway 和 Qwen
后台就绪。

2026-11-12 已按用户指示完成受控切换：停止 Windows 云端 Connector 后，端侧
Gateway 和 Connector 常驻运行。Dashboard 状态 API 显示 `deployment_mode=edge`、
`instance_id=m1-robot-edge-candidate`、实时模型
`qwen-audio-3.1-realtime-flash`、后台 `qwen3.8-flash` 且状态 `ready`；
音频输入与厂商事件连接均为 `ready`，麦克风 `ws-input-` 消费者在线。Windows 云端
Gateway 端口 `18888` 已关闭。尚未进行真人语音端到端对话测试，也未配置开机自启。

端侧运行状态：

```sh
ssh root@192.168.137.132 'bash /userdata/developer/audio-agent/scripts/edge-service.sh status'
```

受控回退时先停止端侧：

```sh
ssh root@192.168.137.132 'bash /userdata/developer/audio-agent/scripts/edge-service.sh stop'
```

随后在 Windows PowerShell 执行 `deploy/audio-agent-edge/restore-cloud.ps1`，并检查
Dashboard Agent 状态变为 `cloud`。

## 同句唤醒命令与讲话片段绑定（2026-11-29）

local-ASR 可能在整句结束后才确认“你好M1”。待机音频不能全部重放，否则模型会回答唤醒词；也不能
全部清空，否则“你好M1，到我这边来”中的命令会一起丢失。当前 worker 根据识别文本估算关键词后的
命令后缀，向 Connector 提供有界 `replay_ms`：仅关键词返回 0，含后续命令时只保留后缀。快速 KWS
仍不重放关键词。release 校验同时检查 `wake-word.mjs` 和 `wake_asr.py` 的这份契约。

`m1_approach_caller` 的讲话证据允许由多个相邻 speaker VAD 片段组成，但所有片段必须唯一重叠当前
Agent turn、属于同一音频实例和时序源，且相邻间隔不超过 500 ms。合并结果使用完整采集序列范围和
稳定的 `merged-*` 证据 ID；跨轮次、跨流、长间隔、缺字段或音频 discontinuity 继续失败关闭。

当前部署版本为 `edge-20261129-085737-fa27703-c0e1a49b`。保存的真实失败轮次离线重放已从
`ambiguous_utterance_audio` 变为 `ready`，未在冒烟测试中请求运动。

## 明确召唤的确定性触发（2026-11-30）

真实前左测试中，Realtime连续两次准确转写“到我这边来”，却只生成口头回复而没有工具调用。
Connector现监听最终用户转写：对严格限定的“过来/到我这边来/靠近我”等明确召唤保留250 ms模型
工具调用窗口；模型已调用时取消后备，否则使用同一turn的speaker时间证据进入相同Dashboard靠近链。
否定句和普通叙述不触发，重放事件不触发，发布前测试覆盖去重与同turn绑定。

## 云端源码与端侧版本同步

2026-11-29 增加发布前正向集成闸门：`sync-edge.ps1` 对实际组装 stage 检查 Gateway 讲话观察、
断线清理、lifecycle 接线与 native wake 配置，并运行 `test/replay-approach-chain.mjs`。
回放使用仓库 `.test-venv` 的 Python，报告保留在 `.sync-work/<release>-approach-replay.json`；
失败时不连接部署步骤。它验证真实软件链，但传感器与厂家执行反馈为模拟，不代表物理成功。
默认检查模式也执行回放；单独运行回放脚本时可通过 `--python` 指定已有 Python 环境。

直接运行：

```powershell
node deploy/audio-agent-edge/test/replay-approach-chain.mjs
```

未闭合 speaker 段及 Gateway turn 超过 10 秒关联窗口后不再污染新呼叫。靠近工具默认停止距离
由 Dashboard `person_approach.stop_distance_m=0.5` 配置。厂家跟随点和 StopHold 同步为 0.50 米，更新后重启相关服务并回读参数。
`arrival_contract` 仍只代表配置，不代替物理到达。HeadOnly失败后允许有限转头补扫；Dashboard请求预算23秒、
Client Action预算28秒，覆盖15秒搜索和收尾。补扫、俯仰修正、参数等内部状态不向实时模型逐项播报。

Dashboard搜索现先在原有安静等待内核验当前画面，必要时将HeadOnly与视觉检查并行；
找到候选后仍验证同一人物、LiDAR与厂家polar。Agent工具契约与普通对话保持一致，内部操作日志保留搜索证据和耗时。
完整软件回放增至16个场景，新视觉路径使用真实搜索控制器，覆盖厂家Stop复位后有限头姿恢复，模拟硬件反馈与时间；不作为实机提速或到达证据。

当前发布入口为 [sync-edge.ps1](../../../deploy/audio-agent-edge/sync-edge.ps1)。它仅从本仓库的 `bundle/` 复制端侧源码、
应用 `overlays/` 中的补丁，再校验文件哈希并运行离线回放。Qwen 运行时快照的上游提交与来源
记在 [`SOURCE_PROVENANCE.json`](../../../deploy/audio-agent-edge/bundle/SOURCE_PROVENANCE.json)；发布包包含 Apache-2.0
许可及 NOTICE。`release-manifest.json` 记录本仓库提交、工作区状态、Qwen 上游提交和
组装后每个文件的 SHA-256。

在仓库根目录运行离线构建，不连接机器人：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

只读比较机器人当前版本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
```

明确指定机器人后，安装并切换运行版本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

部署流程先校验传输包，再在新的 `releases/edge-*` 目录校验所有文件，复用相同
锁文件对应的依赖（锁文件不同则重新安装），最后停止旧端侧 Agent 并启动新版本。
启动健康检查失败会恢复上一版本。`run/active-release` 记录当前版本；旧版本目录
保留用于回退。机器人上的 `scripts/install-release.sh` 与
`scripts/activate-release.sh` 执行安装和切换。

2026-11-12 已将六笔功能提交推送到 `origin/feat/m1-robot`，并发布运行
`edge-20261112-112640-d4bfab8-19be85da`。端侧记录的 Git commit 为
`d4bfab88cb067e81b758d5625e6f59ed57190e64`，工作区状态为干净；源码树哈希为
`19be85da8f0f8f3c6833e7975a94c52b377514e05c661efeb6cdee8ef88e7d51`。
重新运行检查命令显示两端一致；机器人上全部 347 个文件复验通过，Dashboard
显示端侧 Agent 在线，Qwen 后台与音频输入均为 `ready`。

音频服务和 Dashboard 在机器人上是独立服务，本脚本只同步 Agent 运行包。
说话人识别及登记代码已合入 `ff37d370`；视觉服务的人物跟踪和 Dashboard
跟踪页面已合入 `d4bfab88`。两笔提交均已推送到 `origin/feat/m1-robot`。
机器人上的模型文件和私人说话人登记数据不在仓库中；在用音频服务、视觉服务及
Dashboard 未在本次 Agent 版本同步中重启或覆盖。

Dashboard 已增加 Audio Agent 部署位置：状态 API 返回 `deployment_mode`，页面概览与
服务卡片显示“云端”“端侧”或“未标记”。旧云端 Connector 的心跳通过
`m1-robot-primary` 识别为云端；当前端侧 Connector 显式上报 `edge`。
部署前原 Dashboard 四个文件备份于
`/userdata/developer/dashboard/backups/before-agent-location-20261112.tgz`；
部署时保留了机器人上比本地副本更新的视觉跟踪代码。

## 说话人 Harness（2026-11-12）

端侧 Agent 已切换到 `edge-20261112-151631-da525de-090ff110`。M1 Connector 常驻连接
`127.0.0.1:8093/ws/speakers/events`，转写和声纹结果只存入后台逐轮记录
`run/m1-speaker-turns.json`，不向实时模型发布 `speaker.annotation` 文本。
前后台通过 `m1_get_speaker` 按 current、previous、turn_id 或 search 查询，返回
verified、unknown、pending 或 unavailable。长句允许多个片段和迟到结果；身份冲突
返回 unknown，缺失结果不继承前一位说话人。记录最多保留 200 轮，按 session 隔离。
前台和后台只注册 `m1_get_speaker` 和 `m1_manage_speaker`；注册采集由 audio_service
多片段累计并自动完成，status、阈值和识别过滤原因不再暴露给模型，留在 Dashboard/服务
状态接口。Dashboard 显示 `deployment_mode=edge`、`speaker_identity=ready`；
端侧只读冒烟验证模型 ready，说话人档案及事件缓存由 audio service 管理。当前 Gateway
session 为 `debug-20261112-2310`。该 release 来自工作区快照，manifest
中的 `sourceDirty=true`，尚未创建对应 Git 提交。

声纹注册允许仅传 `display_name`，Connector 自动分配唯一 ID；缺少姓名与 ID 时返回
`needs_input` 并等待补充，不会请求注册接口。只有工具返回 `active=true` 才提示采集已开始，
HTTP 422 会保留具体参数验证说明。该修复使用声纹 Bridge 的 10 项定向测试验证。
