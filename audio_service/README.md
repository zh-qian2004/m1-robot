# audio_service：机器人音频服务

音频服务复用厂家 `media_audio` 的麦克风和扬声器通道，向 Agent 与 Dashboard 提供本地 HTTP/WebSocket 音频能力。服务配置在 [`config/service.json`](config/service.json)，播放和主服务默认监听 `127.0.0.1:8091`，独立麦克风输入和讲话事件服务默认监听 `127.0.0.1:8093`。

## 已接入能力

- 实时输入、讲话事件、音频流分发和状态/健康接口。
- TTS 合成、播放队列、打断与输出通道准备。
- 声源线索和时序诊断；声源方向只用于找人搜索，不直接驱动底盘。
- 声纹识别、指定说话人实时门控、自动注册和姓名绑定。准确率需用独立标注样本验收。

Agent 使用这些服务提供唤醒后的连续对话、播报打断、讲话原文和身份查询，以及声纹档案管理。设置持续生效的听取目标后，音频服务只向对话链路放行目标说话人的实时窗口；唤醒检测使用独立原始音频流。音量和声源转头通过 Dashboard 接入。用户可调用的工具与启用条件见[Agent 功能清单](../docs/reference/agent-capabilities.md)。

默认 `run-input.sh` 使用 `AUDIO_INPUT_SPEAKER_MODE=auto`。仓库当前 [`speaker.json`](config/speaker.json) 选择 `x5_bpu_campplus`，因此自动进入 `identity` 模式；机器人必须提供 `libdnn.so`、`kaldi_native_fbank` 和配置所指向的 BPU 模型。启动后通过 8093 的 `GET /api/speakers/status` 确认模型和身份服务已就绪。CPU `sherpa_onnx_campplus` 仍可配置，`auto` 在该后端下会进入 `timing_only`。相关装配见 [`input_main.py`](src/input_main.py)；完整数据流见[说话人身份与听取目标](../docs/architecture/speaker-identity-and-listening.md)。

## 本地开发

在仓库根目录安装开发依赖并运行服务测试：

```powershell
python -m pip install -r audio_service/config/requirements.txt numpy
python -m pytest audio_service/tests
```

测试使用模拟接口，不要求启动机器人录音。具体离线回放和各服务依赖见[开发指南](../docs/development.md)。

## 机器人部署

服务目录是 `/userdata/audio_service/`。先按[机器人部署指南](../docs/deployment/robot.md)准备厂家音频域、Python 环境、脚本执行权限和机器人上的 `config/runtime.env`。启动与状态命令为：

```sh
/userdata/audio_service/scripts/run.sh
/userdata/audio_service/scripts/status.sh
/userdata/audio_service/scripts/stop.sh
```

首次安装、源代码同步和启动顺序见[机器人部署指南](../docs/deployment/robot.md)。运行日志和采样数据保存在机器人服务目录，不提交到 Git。
