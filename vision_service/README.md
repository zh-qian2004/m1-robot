# vision_service：视觉结果服务

视觉服务接入厂家人员检测结果，整理人体框、短时轨迹、采集时间和健康状态，默认监听机器人本机 `127.0.0.1:8092`。配置见 [`config/service.json`](config/service.json)。原始相机帧不通过 Python 服务集中复制。

## 功能

- 人员检测、短时 `track_id` 和 Dashboard 画面叠加。
- 视觉时序与人物几何的只读诊断。
- 为呼叫者搜索提供可见人物线索。

Agent 通过 `m1_get_vision_status` 和 `m1_locate_people` 读取这些结果。人员位置采用二维画面坐标，短时 `track_id` 用于跟踪。当前 M1 Agent 的默认工具未接入摄像头截图、看图问答或 OCR。

视觉服务通过 `GET /api/expression` 提供屏幕状态，通过 `POST /api/expression` 接收 Agent 的交互状态并发布表情索引。对话内容驱动的表情决策使用设备上配置的外部模型服务。[Agent 功能清单](../docs/reference/agent-capabilities.md#屏幕与绘图) · [部署与凭据](../docs/deployment/robot.md#2-首次准备-python-环境和凭据)

靠近运动的目标由厂家 `/audio_track/polar_target` 提供；本地视觉结果不作为对厂家目标的二次否决。零拷贝相机头时间锚定、短时跟踪算法与 `ResultBus` 实现见[视觉服务实现](../docs/architecture/vision-service-implementation.md)；验收范围见[工程 TODO](../TODO.md)，历史算法、话题和实测记录见[原始视觉服务笔记](../docs/history/service-notes/vision-service-2026-12-06.md)。

## 本地开发

```powershell
python -m pip install -r vision_service/config/requirements.txt pytest
python -m pytest vision_service/tests
```

有关无机器人开发和模拟验证见[开发指南](../docs/development.md)。

## 机器人部署

服务目录是 `/userdata/vision_service/`。先按[机器人部署指南](../docs/deployment/robot.md)准备厂家 ROS 2 消息、Python 环境和脚本执行权限，再运行：

```sh
/userdata/vision_service/scripts/run.sh
/userdata/vision_service/scripts/status.sh
/userdata/vision_service/scripts/stop.sh
```

通过机器人本机的 `GET http://127.0.0.1:8092/api/health` 查看 ROS 和处理器健康状态。
