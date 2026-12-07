# 视觉服务（`vision_service`）实现

[`vision_service/`](../../vision_service/README.md) 全部为本项目自研，负责把厂家 BPU 多任务检测结果接入为结构化、带权威采集时间锚点与短时跟踪编号（`track_id`）的本地 HTTP/WebSocket 数据流，默认监听 `127.0.0.1:8092`。

## 1. 整体管线与并发模型

[`VisionService`](../../vision_service/src/service.py) 将 ROS 回调、检测解析、短时跟踪和双总线串成一条无额外图像拷贝的轻量管线：

```mermaid
flowchart LR
    ROS["VisionRosRuntime\n(MultiThreadedExecutor x2)"] -->|"raw JSON\n/vision/multitask_result"| DET["ObjectDetectionProcessor\n解析 / 过滤 / 时间锚定"]
    ROS -.->|"仅提取 Header\n/camera/image_nv12"| DET
    DET --> DBUS["detection_bus\n(ResultBus)"]
    DET -->|"on_frame"| TRK["PersonTrackingProcessor\n短时多目标跟踪"]
    TRK --> BUS["bus\n(ResultBus)"]
    BUS --> API["FastAPI :8092\nHTTP & /ws/vision/events"]
```

- **同步回调 + 线程安全总线**：`VisionRosRuntime` 在独立 `rclpy.Context` 的 2 线程 `MultiThreadedExecutor` 中运行，ROS 回调同步驱动 `ObjectDetectionProcessor` → `PersonTrackingProcessor` → `ResultBus.publish()`，组件内部通过细粒度 `RLock` 保护。
- **FastAPI 异步隔离**：[`main.py`](../../vision_service/src/main.py) 将可能阻塞的操作——处理器启停（含探流等待与重复发包）以及 WebSocket 等待新帧（`ResultBus.wait_for_update`）——经 `asyncio.to_thread()` 卸载，不阻塞事件循环。
- **零外部算法依赖**：除 FastAPI / Uvicorn / websockets 与厂家 `rclpy` 外，检测解析与跟踪器全部由 Python 标准库实现。

## 2. 零拷贝相机头订阅与权威采集时间锚定

[`VisionRosRuntime`](../../vision_service/src/ros_runtime.py) 的核心难点是**在不复制相机像素的前提下，为厂家检测结果绑定可信的相机采集时间**：

- **零像素读取**：订阅 `/camera/image_nv12`（`qos_profile_sensor_data`）时，`camera_header_callback` **绝不访问 `message.data`**（状态报告 `image_data_accessed: False`），仅读取 `header.stamp`、`header.frame_id`（正则提取 `seq=(\d+)`）与尺寸，换算单调采集时间 `source_capture_mono = now_mono - (ros_now - stamp)`，写入上限 600 条的环形队列 `camera_headers`。
- **为何不直接按序号对齐**：厂家 `/vision/multitask_result` JSON 中的 `frame_seq` 是厂家 `ImgSubscription` 的内部回调计数，并非相机 `Header` 序号，两者不能直接按数字相等做关联。
- **日志锚点映射（`_refresh_sequence_mapping_anchors` & `capture_binding`）**：
  - 按 `(st_size, st_mtime_ns)` 增量读取 `/userdata/log/vision/img_sub.log` 末尾 128 KiB，解析 `[ImgSub] NV12(shm) #<internal_seq> notify_seq=<camera_seq> ... status=Exact` 记录；若内部序号回退或重复则重置当前 epoch。
  - 在稀疏锚点帧（`source_frame_sequence % 100 == 0`）上，若日志尚未落盘，最多等待 0.5 秒（每 10 ms 轮询一次）；匹配到唯一相机头后将 `source_timestamp_kind` 升级为 `vendor_img_sub_log_anchor_camera_header_ros_clock`。
  - **显式禁止非锚点外推**（`extrapolation_authorized: False`）：非锚点帧保持 `receipt_only_capture_time_unavailable`，宁可标明未锚定也不伪造采集时间，供下游靠近诊断严格判别。

## 3. 人体检测解析、源启停所有权与脱敏

[`ObjectDetectionProcessor`](../../vision_service/src/processors/object_detection.py) 继承 [`BaseProcessor`](../../vision_service/src/processors/base.py)（五态：`stopped / starting / running / degraded / failed`）：

- **源开关所有权（`owns_source_enable`）**：启动前先探测 0.75 秒是否已有现成检测流；若已有其他消费者开启了检测，则直接复用且 `owns_source_enable=False`，停止时不发关闭指令，避免误关厂家或其他模块的视觉输入。需要主动开启时，向 `/vision/multitask_detect_flag` 间隔 0.1 秒连发 3 次 `1`（停止时连发 3 次 `0`）。
- **只提取人体框**：从 `960x544` 多任务输出中**只保留 `body_boxes`**（置信度 ≥ 0.5，裁切至画幅内，同时输出像素框与 `[0, 1]` 归一化框），将 `head_boxes / face_boxes / hand_boxes` 记入 `ignored_source_boxes` 统计。
- **调试快照严格脱敏（`sanitize_source_metadata`）**：为 `/api/vision/debug/source/latest` 保留原始坐标统计时，拒绝超过 2 MiB 的输入，剔除所有疑似媒体/二进制字段（`image / jpeg / nv12 / base64 / buffer / data` 等）与自由文本，并限制嵌套深度 ≤ 7、节点数 ≤ 8192、序列化体积 ≤ 128 KiB。
- **陈旧降级**：运行超过 3 秒预热期后，若超过 1.0 秒未收到新原始消息，处理器状态自动报告为 `degraded`。

## 4. 无依赖短时人员跟踪状态机

[`PersonTrackingProcessor`](../../vision_service/src/processors/person_tracking.py) 在归一化 `[0, 1]` 人体框上实现轻量的 `iou_center_motion` 短时跟踪：

```mermaid
stateDiagram-v2
    [*] --> tentative : 未匹配检测分配新 track_id
    tentative --> confirmed : hits >= 2\n发射 person_entered
    tentative --> [*] : missed_frames > 10
    confirmed --> lost : 未匹配 (missed_frames += 1)
    lost --> confirmed : 过期前重新匹配\n(不重复发射 entered)
    lost --> [*] : missed_frames > 10\n发射 person_left
```

1. **回放拒绝与断档重置**：忽略时间戳非单调或 `sequence` 重复的帧；若两帧间隔超过 `1.0 s`（`input_gap`）或 `sequence` 回退（`source_sequence_restart`），清空活跃轨迹、轮换 UUID `tracking_epoch`（**但不重置递增的 `next_track_id`**）并发出 `tracking_reset` 事件。
2. **常速预测与联合门控匹配**：按上一帧速度估计预测当前位置 `box + (vx, vy) * dt`；仅当 **IoU < 0.2 且中心欧氏距离 > 0.18** 同时不满足时拒绝配对；其余候选按综合分 `0.75 * IoU + 0.25 * max(0, 1 - dist / 0.18)` 降序贪心 1 对 1 匹配。
3. **平滑与方向判定**：框坐标 EMA（`alpha = 0.65`）、速度 EMA（`alpha = 0.50`，单位 `normalized_per_second`）；当 `max(|vx|, |vy|) < 0.04` 判为 `stationary`，否则按主轴输出 `left / right / up / down`。
4. **生命周期事件**：新轨迹从 `tentative` 起步，命中 2 帧晋升 `confirmed` 并首次触发 `person_entered`；失配转为 `lost`（仍留在输出中以防闪断），连续失配超过 10 帧删除并触发 `person_left`。

## 5. `ResultBus` 并发分发与 `/api/expression` 现状

- **[`ResultBus`](../../vision_service/src/result_bus.py)**：基于单一 `threading.Condition` 与容量 100 的环形历史队列实现“最新状态优先”总线。每次 `publish()` 递增 `bus_sequence`、深拷贝存储并唤醒所有等待者；`WS /ws/vision/events` 每次醒来只取最新帧（慢客户端自动跳过中间帧，不积压内存），空闲 5 秒发送 `vision_heartbeat`。注意 `GET /api/vision/detections/latest` 与 `GET /api/vision/tracks/latest` 均读取跟踪后的 `SERVICE.bus`（超过 1.5 s 标记 `stale=true`）。
- **资源监控（[`metrics.py`](../../vision_service/src/metrics.py)）**：`ResourceMonitor` 读取 `/proc/self/{stat,status}` 与地瓜 X5 BPU sysfs（`/sys/devices/system/bpu/`），汇总进 `/api/health`。
- **`/api/expression` 缺口说明**：[`config/service.json`](../../vision_service/config/service.json) 保留了 `expression` 配置段，[`ros_runtime.py`](../../vision_service/src/ros_runtime.py) 也已创建 `/emoji/index` 的 ROS 发布与订阅通道（`publish_expression()`），但 [`main.py`](../../vision_service/src/main.py) 尚未注册 HTTP `/api/expression` 路由，也没有模块调用 `publish_expression()`。因此端侧 `ExpressionBridge` 与 LCD 显示脚本目前对该路由会收到 404。

## 6. 核心文件速查

| 关注点 | 文件 |
| --- | --- |
| HTTP/WS 入口与配置 | [`main.py`](../../vision_service/src/main.py)、[`config/service.json`](../../vision_service/config/service.json)、[`scripts/run.sh`](../../vision_service/scripts/run.sh) |
| 服务装配与总线 | [`service.py`](../../vision_service/src/service.py)、[`result_bus.py`](../../vision_service/src/result_bus.py)、[`metrics.py`](../../vision_service/src/metrics.py) |
| ROS 运行时与时间锚定 | [`ros_runtime.py`](../../vision_service/src/ros_runtime.py) |
| 检测解析与短时跟踪 | [`processors/base.py`](../../vision_service/src/processors/base.py)、[`processors/object_detection.py`](../../vision_service/src/processors/object_detection.py)、[`processors/person_tracking.py`](../../vision_service/src/processors/person_tracking.py) |
