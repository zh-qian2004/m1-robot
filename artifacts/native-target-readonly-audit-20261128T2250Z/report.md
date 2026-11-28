# 厂商人物极坐标只读审计

时间：2026-11-28 22:50–23:02（Asia/Shanghai）

## 目的

在不启动 FullPlan、不控制头部和车轮的前提下，核实厂商 `/audio_track/polar_target`
能否为当前唯一视觉人物提供角度、距离和目标存在性，作为“本次呼叫者 → 厂商 FullPlan 目标”
关联链的输入。同时复核校准准备接口是否在 ROS SetBool 真正完成后才返回。

## 操作边界

- 只调用 `/audio_track/follow_polar_control` 开启人物极坐标生产器。
- 采集 12 个联合只读快照后，使用同一 preparation token 关闭生产器。
- 未调用 `/start_to_audio_track`，未发送头部或底盘命令，未录制音频。
- 结束确认：控制器 `idle`、FullPlan inactive、左右轮速均为 `0`。

## 观测结果

- 12/12 个快照中，仓库视觉跟踪器均只有一个确认人物：tracking epoch
  `0c2d85b26bc74437b96e6c22fa330634`、track ID `702`。
- 该人物位于画面右侧且部分贴近边缘；归一化框约为
  `x1=0.588–0.608, x2=0.993–0.997`。
- 同期 LiDAR 序号从 `16310` 增长到 `16379`，接收链持续更新；样本报告的 scan age
  约 `278–445 ms`。
- 12/12 个厂商极坐标结果均为 `target_lost`：`angle=0`、`distance=-1`、
  `head_buffer=-1`、`has_face=false`。因此没有可用于拟合单位、符号或时序的有效角距。
- 这证明当前阻塞不只是“还没解释厂商角度单位”：在仓库视觉已稳定跟踪唯一人物时，
  厂商 FullPlan 的目标生产器仍可能不给目标。由于 FullPlan 不支持传入 target ID/ROI，不能把
  仓库 track `702` 强制绑定给它。

## 发现并修复的准备接口竞态

首次启停时，HTTP 响应可能在 rclpy 的状态回调落地前返回，表现为 ROS 服务实际将成功、但响应仍是
`pending=true, ready=false`。根因是同步 waiter 和先注册的 done callback 在 rclpy 中没有可依赖的
执行顺序。

修复后，同一完成 future 的状态转换由同步 API 路径或异步回调中的一个幂等地结算。实机复测：

- enable 返回：`pending=false, ready=true, owned=true, "audio_track started"`；
- stop 返回：`pending=false, ready=false, owned=false, "audio_track stopped"`；
- 最终 FullPlan inactive、控制器 `idle`、左右轮速 `0`。

部署文件：`/userdata/developer/dashboard/src/interaction_ros.py`

SHA-256：`29fda0409db4b94b96d529791914d57925245bd8f14430c8dc0582753ad92752`

备份：`/userdata/developer/dashboard/backups/20261128T2255-preparation-race/interaction_ros.py`

Dashboard 重启后 PID：`6898`。相关本地测试：`55 passed, 10 subtests passed`；
Dashboard 全量回归：`332 passed, 8 skipped, 31 subtests passed`。

## 工程结论

FullPlan 仍不能成为当前 Target 的安全执行路线：它既不接受外部目标标识，本次又没有为唯一可见人物
产出有效极坐标。下一步应继续保持运动门关闭，优先评估能否以仓库自己的视觉—LiDAR几何目标驱动
一个受限、可审计的运动路线；除非厂商目标在后续自然场景中自行恢复并能通过独立关联验证，否则不再
把“接口 ready”当作可用目标锁。
