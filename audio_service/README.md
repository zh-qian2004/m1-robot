# audio_service：机器人音频服务

音频服务复用厂家 `media_audio` 的麦克风和扬声器通道，向 Agent 与 Dashboard 提供本地 HTTP/WebSocket 音频能力。它不直接占用声卡。服务配置在 [`config/service.json`](config/service.json)，默认监听 `127.0.0.1:8091`。

## 已接入能力

- 实时输入、讲话事件、音频流分发和状态/健康接口。
- TTS 合成、播放队列、打断与输出通道准备。
- 声源线索和时序诊断；声源方向只用于找人搜索，不直接驱动底盘。
- 声纹识别、自动注册和姓名绑定的代码路径。准确率需用独立标注样本验收。

上述能力的现场表现以独立证据为准。历史调查和接口细节保存在[原始服务笔记](../docs/history/service-notes/audio-service-2026-12-06.md)。

## 本地开发

在仓库根目录安装开发依赖并运行服务测试：

```powershell
python -m pip install -r audio_service/config/requirements.txt pytest pytest-asyncio
python -m pytest audio_service/tests
```

测试使用模拟接口，不要求启动机器人录音。具体离线回放和各服务依赖见[开发指南](../docs/development.md)。

## 机器人部署

服务目录是 `/userdata/audio_service/`。需要厂家 ROS 2 中间件、`media_audio`、ffmpeg、Python 环境以及仅保存在机器人上的 `config/runtime.env`。启动与状态命令为：

```sh
/userdata/audio_service/scripts/run.sh
/userdata/audio_service/scripts/status.sh
/userdata/audio_service/scripts/stop.sh
```

首次安装、源代码同步和启动顺序见[机器人部署指南](../docs/deployment/robot.md)。运行日志和采样数据保存在机器人服务目录，不提交到 Git。
