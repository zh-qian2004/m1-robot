# 用户指定0.3米停止门槛

2026-11-29。用户要求由0.8米进一步改为0.3米。

## 参数

- 厂家 `data_source.follow_distance_` 与 `stop_hold_distance_threshold_`：0.8→0.3。
- 图像边缘停止开关保持false，HeadOnly/FullPlan俯仰命令保持25。
- `follow_min/max_radius=0.4/1.0` 是局部候选点半径，不是到人停止距离，保持；厂家零速点随门槛为0.25米。
- Dashboard默认目标0.3米、软件判定带0.25–0.35米；这不是测距精度声明。
- 原minimum_clearance=0.65会阻挡到达，改为0.2。保守速度×时间预算由2改为3米，使2米起点的慢速接近不会先耗尽预算；15秒执行期限保持。
- API与可选工具距离下限同步0.3；默认语音入口仍从Dashboard读取距离，不复制默认值。

## 机器人重载证据

独立重启audio_track_main：PID31165→3119，其余厂家节点保持。
配置SHA：`4bf4b13db2fcd1172f6e3a785c159063bc54aa8c1e11b5c6ae83ad338c6ae6bd`
→ `818d8bc546d2265fa633203e781d53e4c26e61ff56a6a5ffc1c16f3de9b13adc`。
六项参数回读和新进程核验通过。可回滚receipt：
`/userdata/developer/dashboard/run/approach-distance03-20261129.json`。

机器人已移出充电桩、装车且双轮停止。本轮只更新服务与配置，没有启动靠近、录音或放音。
真实0.3米停止表现尚未验证，V2端到端仍为“有问题”。

## 近距离融合与软件验证

回放将人体前景改为固定物理宽度，使其随接近在图像中自然变宽；旧的固定角宽会制造一个不断缩小的人。
由此发现当前人物框覆盖上一帧LiDAR时，会同时纳入两侧背景墙碎簇。旧逻辑在验证前景边界前就把它们计作多个候选，导致提前终止。
现在先对每组执行原有深度突变、边界和宽度验证，再要求唯一有效前景；两个有效前景仍拒绝，不按距离选最近者，所有几何阈值保持。

- Controller、API、人员融合、回放及厂家配置工具定向测试：108 passed、1 skipped、32 subtests passed。
- Agent工具测试：8/8。
- 完整Agent工具→FastAPI→生产profile→融合→控制器→lifecycle回放：10/10；正常、零接收延迟、有限补扫三条正向分支均到达配置距离带。
- 发布组装包独立重复通过上述10项回放。硬件输入为模拟数据，不代表物理接近或停距精度。
- 只读交叉检查未发现当前FullPlan主链还有旧距离门槛阻止0.3米目标；非主线route-audit和无配置fallback保持原兼容行为。

## 发布

- Dashboard PID9715；备份：`/userdata/developer/dashboard/backups/before-distance03-20261129`。
- Agent：`edge-20261129-123415-fa27703-0bf83faa`，373文件manifest校验通过，worker PID11567，supervisor healthy。
- Dashboard配置SHA：`ede9db2a9ebcc51f519ea5e8db16e7005f0a1e3654f3876c44a22684606d94e2`。
- PersonFusion SHA：`a52791fe1dc1bbf03a1ecb2215480ad93e2021ab319459b5fbdedf26e46fc1b9`。
- [运行审计](../approach-distance03-runtime-20261129/report.md)：三轮服务均健康且状态一致；15项运行文件中14项与仓库相同，唯一差异为此前明确保留的现网DSP。
  线上Controller回读目标0.3、容差0.05、厂家StopHold记录0.3，合同相容；控制器idle、厂家会话inactive、双轮0/0、已装车且未充电。
