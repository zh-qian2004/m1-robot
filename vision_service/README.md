# vision_service：视觉结果服务

视觉服务接入厂家人员检测结果，整理人体框、短时轨迹、采集时间和健康状态，默认监听机器人本机 `127.0.0.1:8092`。配置见 [`config/service.json`](config/service.json)。原始相机帧不通过 Python 服务集中复制。

## 功能

- 人员检测、短时 `track_id` 和 Dashboard 画面叠加。
- 视觉时序与人物几何的只读诊断。
- 为呼叫者搜索提供可见人物线索。

靠近运动的目标由厂家 `/audio_track/polar_target` 提供；本地视觉结果不作为对厂家目标的二次否决。验收范围见[工程 TODO](../TODO.md)，历史算法、话题和实测记录见[原始视觉服务笔记](../docs/history/service-notes/vision-service-2026-12-06.md)。

## 本地开发

```powershell
python -m pip install -r vision_service/config/requirements.txt pytest
python -m pytest vision_service/tests
```

有关无机器人开发和模拟验证见[开发指南](../docs/development.md)。

## 机器人部署

服务目录是 `/userdata/vision_service/`；需要厂家 ROS 2 消息和 Python 环境：

```sh
/userdata/vision_service/scripts/run.sh
/userdata/vision_service/scripts/status.sh
/userdata/vision_service/scripts/stop.sh
```

首次安装、源代码同步与启动顺序见[机器人部署指南](../docs/deployment/robot.md)。
