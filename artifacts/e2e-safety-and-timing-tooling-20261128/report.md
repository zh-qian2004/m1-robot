# E2E 安全门与音频时序工具记录

时间：2026-11-28 22:40（Asia/Shanghai）

## 结论

**有问题：项目 Target 尚无独立端到端成功证据。** 本轮没有开放运动；完成的是安全门、部署可靠性和可复用采样工具修复。

## 已完成

1. `ApproachPerception.status()` 公开 `deployable`、`motion_allowed`、`motion_authorized`。
2. `ApproachController.start()` 在感知准备和 FullPlan 之前显式要求 `motion_authorized=true`。
3. 当前实机候选 profile 为 `deployable=false`、`motion_allowed=false`，实机返回 `motion_authorized=false`。
4. Dashboard `/api/health` 增加实际进程 PID；`scripts/run.sh` 启动前拒绝未跟踪的 8080 监听者，并只接受 PID 与新进程一致的健康响应。
5. 清理了 PID 文件与监听者不一致的旧 Dashboard；后续安全门与实时负载修复部署后的实际监听 PID 为 `2127`。
6. `/lidar_enable` 返回 `success=True`，重启后 LiDAR 再次恢复新鲜扫描。
7. `collect-audio-pipeline-timing.py` 的录音状态轮询改为与音频 WebSocket 并行；短测由错误的 45 帧恢复到 358 帧、零丢帧。
8. 音频统计包增加服务端单调时钟锚点；采集 manifest 增加外部设备、摆位和信号 ID。
9. 新增 `audio_service/scripts/run-external-audio-timing-collection.py`。只有用户执行命令才会开始有界录音；包装器在机器人同一单调时钟域运行采集器，返回 `ready=true`，完成后下载并运行失败关闭分析。
10. 修复 10 Hz 感知轮询和诊断接口默认复制 600 条相机帧头历史的问题；普通传感器响应从约 `210 KB` 降至约 `14 KB`，历史仅由校准流程显式请求。
11. 优化后 20 秒只读审计取得 57 个唯一 LiDAR 帧且无 HTTP 错误，开发质量门通过；产物仍明确禁止激活 profile。
12. FullPlan 控制循环不再复制诊断历史或查询无关 TF；厂家规划器配置速度不再冒充已验证物理速度上界。当前 `travel_limit_fallback_verified=false`，没有新鲜里程计就不能启动。
13. 新增可复现的 10 秒外部宽带探测信号及 manifest，信号 ID 为 `external-broadband-chirp-v1:9b2cc981bfc3e568`。外部时序包装器已改为复用既有 `SessionLog`/交互提示框架，单命令管理三轮，支持确认、重采、返回、草稿退出和 `--resume`，现场命令已写入 `FIELD_TODO.md`。

## 作废数据

以下记录由当前开发电脑扬声器产生。根据用户明确约束，它们仅保留作故障诊断，**不得用于标定、验收或 profile**：

- `artifacts/audio-pipeline-timing-20261128T1336Z-external-laptop-noise-1`
- `artifacts/audio-pipeline-timing-20261128T1341Z-external-laptop-noise-2`
- `artifacts/audio-pipeline-timing-20261128T1347Z-external-laptop-probe-3`

机器人自扬声器记录同样不代表外部呼叫者：自播放会激活回声抑制并造成输入积压/时间轴重锚，因此只用于回声链诊断。

## 验证

- Dashboard 全量：`331 passed, 8 skipped, 31 subtests passed`。
- Audio Service 全量测试进度到 `100%` 且退出码为 0；新增外部信号生成器与采集器定向测试 `5 passed`。
- 实机只读调用：`POST /api/approach/resolve` 返回 `needs_target`，`movement_requested=false`、`movement_started=false`。
- 最终部署后再次执行只读 smoke：调用前后左右轮速均为 0，控制器 `idle`，无活动 motion command；`motion_authorized=false`、`travel_limit_fallback_verified=false`。

## 部署与回滚

- Dashboard 备份：`/userdata/developer/dashboard/backups/20261128-motion-authorization/`、`/userdata/developer/dashboard/backups/20261128-startup-identity/`
- 实时负载与行程门备份：`/userdata/developer/dashboard/backups/20261128-runtime-history-load/`、`/userdata/developer/dashboard/backups/20261128-travel-bound-gate/`
- 音频采集器备份：`/userdata/audio_service/backups/20261128-external-collector-metadata/`
- 当前 Dashboard PID：`2127`
- 当前无线入口：`192.168.137.169`；本机转发：`http://127.0.0.1:8080`

## 仍阻塞

- 外部独立声源的联合时序证据尚未采集，`timing_verified=false`。
- 非锚点视觉接收延迟、LiDAR 上游延迟与厂商原生目标映射仍未冻结。
- 重启后的业务参数当前报告 `is_on_car=0`、`is_charging=1`；在运动验收前必须重新满足未充电、已装车条件，但当前无需用户处理。
