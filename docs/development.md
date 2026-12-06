# 开发与验证

本页是当前开发入口。实验过程、现场日志和旧部署记录统一从[文档索引](README.md)进入，不作为新环境的安装指令。

## 代码边界

| 目录 | 负责内容 |
| --- | --- |
| `audio_service/` | 厂家音频通道上的输入、TTS、讲话事件、声纹与声源线索 |
| `dashboard/` | 状态页、头部跟随、厂家 FullPlan 适配与独立停止 |
| `vision_service/` | 厂家视觉结果接入、人体框与短时轨迹 |
| `deploy/audio-agent-edge/bundle/examples/m1-robot/` | 语音 Agent 的 M1 接入、工具、屏幕和唤醒 |
| `deploy/audio-agent-edge/bundle/{server,shared,cli,...}` | 随仓库维护的 Qwen 运行时快照；来源见 `SOURCE_PROVENANCE.json` |
| `deploy/audio-agent-edge/overlays/` | 发布时应用的 M1 补丁 |

运动能力先审计厂家原生实现；FullPlan 为当前第一执行路线，厂家 Navigation 为证据充分后的后备。本地视觉与 2D LiDAR 测距用于只读诊断。[当前工程优先级](../TODO.md)

## 无机器人开发环境

推荐 Windows PowerShell、Node.js 22.22.2+、Python 3.10+。从仓库根目录创建虚拟环境，以下命令不会连接机器人：

```powershell
python -m venv .test-venv
.\.test-venv\Scripts\python.exe -m pip install -r dashboard/config/requirements.txt httpx pytest pytest-asyncio
.\.test-venv\Scripts\python.exe -m pip install -r audio_service/config/requirements.txt
.\.test-venv\Scripts\python.exe -m pip install -r vision_service/config/requirements.txt
```

运行与改动对应的测试：

```powershell
.\.test-venv\Scripts\python.exe -m pytest dashboard/tests
.\.test-venv\Scripts\python.exe -m pytest audio_service/tests
.\.test-venv\Scripts\python.exe -m pytest vision_service/tests
node --test deploy/audio-agent-edge/test/approach-context.test.mjs deploy/audio-agent-edge/test/approach-intent.test.mjs deploy/audio-agent-edge/test/approach-lifecycle.test.mjs deploy/audio-agent-edge/test/audio-output-preconnect.test.mjs deploy/audio-agent-edge/test/expression-audio-preparing.test.mjs
```

完整 Agent 发布包与靠近链软件回放：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1
```

该命令组装 `bundle/`、应用补丁、核对清单并运行模拟硬件的回放；产物在 `deploy/audio-agent-edge/.sync-work/`。回放可以发现软件接线和停止条件问题，但不证明物理靠近或停止距离。

## 配置、凭据与实验数据

版本库保留可分享的配置默认值；密钥仅放机器人上的 `runtime.env` / `edge-credentials.env`，不提交。日志、录音、视频、声纹档案和构建产物不进入 Git。复现问题时提交经过筛选的报告，注明代码提交、环境、时间、输入范围和实际结果。

改动面向外部贡献时请阅读[贡献指南](../CONTRIBUTING.md)。实机部署与验证见[机器人部署](deployment/robot.md)。

修改 `artifacts/` 下的报告后，运行 `python scripts/generate_artifact_index.py` 更新索引；修改 Markdown 链接后，运行 `python scripts/check_docs_links.py`。CI 会检查本地文档链接。
