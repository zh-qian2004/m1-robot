# 开发与验证

本页说明如何在开发机上构建端侧 Agent、选择离线测试范围和检查靠近流程。实机安装与服务检查见[机器人部署](deployment/robot.md)。

## 代码边界

| 目录 | 负责内容 |
| --- | --- |
| `audio_service/` | 厂家音频通道上的输入、TTS、讲话事件、声纹与声源线索 |
| `dashboard/` | 状态页、头部跟随、厂家 FullPlan 适配与独立停止 |
| `vision_service/` | 厂家视觉结果接入、人体框与短时轨迹 |
| `deploy/audio-agent-edge/bundle/examples/m1-robot/` | 语音 Agent 的 M1 接入、工具、屏幕和唤醒 |
| `deploy/audio-agent-edge/bundle/{server,shared,cli,...}` | 随仓库维护的 Qwen 运行时快照；来源见 `SOURCE_PROVENANCE.json` |
| `deploy/audio-agent-edge/overlays/` | 发布时应用的 M1 补丁 |

各模块的内部实现机制、进程通信端口、上游/自研边界与端到端源码阅读路线见[系统架构、代码边界与阅读导览](architecture/implementation-overview.md)。

运动能力先审计厂家原生实现；FullPlan 为当前第一执行路线，厂家 Navigation 为证据充分后的后备。本地视觉与 2D LiDAR 测距用于只读诊断。[当前工程优先级](../TODO.md)

## 无机器人开发环境

使用 Git、Windows PowerShell、`tar.exe`、Node.js 22.22.2 或更新版本以及 Python 3.10–3.12。音频服务使用标准库中的 `audioop`。从仓库根目录在全新虚拟环境中安装依赖：

```powershell
python -m venv .test-venv
.\.test-venv\Scripts\python.exe -m pip install -r dashboard/config/requirements.txt -r audio_service/config/requirements.txt -r vision_service/config/requirements.txt numpy
```

验证分为四层，避免把所有检查都塞进每次修改：

1. **快速回归**：`python scripts/run-fast-regression.py`，覆盖文档链接、声纹门控共享窗口、Dashboard 关键路径、前端 UI 和 Agent 关键契约；目标在常用开发机上 15 秒内完成，不接触机器人。
2. **模块回归**：运行受影响模块的完整测试目录，例如 `.\.test-venv\Scripts\python.exe -m pytest audio_service/tests`。只改文档链接时运行 `python scripts/check_docs_links.py`。
3. **发布包回放**：运行 `deploy/audio-agent-edge/sync-edge.ps1`，验证发布包、覆盖层和模拟硬件接线。
4. **实机验收**：部署后验证真实唤醒、声纹、声源、厂家 FullPlan 和停止距离。离线测试与发布包回放不能替代这一层。

跨服务离线回归按用途分组。报告保存在 `artifacts/offline-regression-*/`，其中 `suite` 记录本次范围。

| 命令 | 范围 |
|---|---|
| `python scripts/run-offline-regression.py` | 默认 `service`，运行三个 Python 服务的日常测试、Dashboard UI 和 Linux 上的端侧守护进程测试 |
| `python scripts/run-offline-regression.py --suite experiments` | 仅运行单独划出的搜索、融合、采集、标定和算法比较测试 |
| `python scripts/run-offline-regression.py --suite all` | 原有完整跨服务离线回归，包含上述两组 |

**靠近流程**。默认发布回放使用 `current_view → vendor_polar → FullPlan`。控制器直接读取厂家会话的 `/audio_track/polar_target`，检查目标是否在本次请求之后更新。模拟输入保留底座状态、车轮反馈、里程计和厂家会话，不提供本地相机、雷达扫描或标定结果。回放用两条录制的对话时间记录检查当前轮次绑定，验证重启后忽略重放事件，并模拟到达、缺少目标、跟丢和 FullPlan 启动失败四种结果。Dashboard 仍提供本地视觉与雷达诊断。显式搜索、视觉居中、融合和标定回放在 `dashboard/tests/test_experimental_approach_replay.py`，不参与默认发布验收。

**声源定位**。日常回归保留经验互谱指纹（`empirical_cross_spectrum`）、定位服务、共享 512 ms 窗口、噪声处理及基础 DSP。几何标定、SRP-PHAT 专项、融合比较、采集计划、录音分析和独立验证归入实验组。分组只影响测试选择，机器人继续按配置加载定位模型。

直接运行测试目录仍包含该目录的实验用例。汇总中的 `tests` 是 JUnit 报告总数，`testcases` 是普通测试用例数，`subtests` 是框架报告的子用例数，`passed`、`failures`、`errors` 和 `skipped` 分开统计。

```powershell
.\.test-venv\Scripts\python.exe -m pytest dashboard/tests
.\.test-venv\Scripts\python.exe -m pytest audio_service/tests
.\.test-venv\Scripts\python.exe -m pytest vision_service/tests
$agentTests = (Get-ChildItem deploy/audio-agent-edge/test -Filter '*.test.mjs' | Sort-Object Name).FullName
node --test $agentTests
```

完整 Agent 发布包与靠近链软件回放：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

该命令组装 `bundle/`、应用补丁、核对清单并运行模拟硬件的回放；产物在 `deploy/audio-agent-edge/.sync-work/`。回放可以发现软件接线和停止条件问题，但不证明物理靠近或停止距离。

[当前 GitHub Actions](../.github/workflows/ci.yml)执行文档链接、列出的 Agent 测试、首次激活与回退测试，以及离线构建回放。上面的本地命令会运行目录内全部端侧 Node 测试；服务测试和新增工具测试按改动显式运行，PR 中写明命令和结果。

## 新增能力

从[扩展 M1 能力](guides/extend-m1.md)开始。指南包含只读 Agent 工具范例、音频和视觉处理器的接入位置，以及验证新文件进入发布包的方法。

## 配置、凭据与实验数据

版本库保留可分享的配置默认值；密钥仅放机器人上的 `runtime.env` / `edge-credentials.env`，不提交。日志、录音、视频、声纹档案和构建产物不进入 Git。复现问题时提交经过筛选的报告，注明代码提交、环境、时间、输入范围和实际结果。

实机部署与验证见[机器人部署](deployment/robot.md)。

修改 `artifacts/` 下的报告后，运行 `python scripts/generate_artifact_index.py` 更新索引；修改 Markdown 链接后，运行 `python scripts/check_docs_links.py`。CI 会检查本地文档链接。
