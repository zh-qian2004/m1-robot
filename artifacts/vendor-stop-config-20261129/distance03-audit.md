# 0.3 米停止门槛：厂家参数核对

2026-11-29，用户将停止门槛改为0.3米。本调查只读本地厂家ELF与通过SSH下载当前YAML；没有改机器人配置、重启服务或发送动作。实际应用由主Agent执行。

## 最小厂家改动

| 参数 | 修改前值 | 本次候选 |
|---|---:|---:|
| `data_source.follow_distance_` | 0.8 | 0.3 |
| `data_source.stop_hold_distance_threshold_` | 0.8 | 0.3 |
| `data_source.enable_head_buffer_stop_` | false | 保持false |
| `data_source.follow_min_radius_` | 0.4 | 保持0.4 |
| `data_source.follow_max_radius_` | 1.0 | 保持1.0 |
| `path_follower.personSlowRange_` | 0.5 | 保持0.5 |
| 两个head profile的startup pitch | 25 | 保持25 |

`follow_min/max_radius`约束机器人原点附近的局部候选目标点半径，不是机器人到人的停止距离。当前ELF
SHA-256为`5fb4256ba1158015ad8adfa7248e15b8c4f8f54d4b06fac59aabfac64474b202`。

- 字符串`findSafeFollowPoint`定位函数`0x10b338`。
- `0x10b55c–0x10b584`按最小/最大候选半径限制局部半径。
- `0x10b618–0x10b62c`把该半径与候选方位传给`0x10b17c`。
- `0x10b17c`直接执行`x=r*cos(theta), y=r*sin(theta)`，没有从人体点减去该半径。
- 障碍距离评分随后在`0x10b630–0x10b688`执行。它是候选点选择，不能把0.4理解为另一个人体StopHold阈值。

厂家YAML明确将`personSlowRange_`作为与StopHold共用enter的近人减速区间，`zero=enter-0.05`。
因此enter改成0.3后，注释所述zero为0.25；没有必要把0.5减速区间也改为0.3。其余厂家障碍检查、
路径终点停止、制动距离规则保留，现场是否因近身视觉丢失或障碍规则提前结束仍需实测，不能由静态改参证明。

## 工具与候选校验

`configure-vendor-approach.py`原已支持正有限距离。本次把CLI默认值改为0.3，避免后续仅调整pitch时意外把距离恢复成0.8；回归测试确认候选半径保持不变。

只读下载的当前配置SHA：
`4bf4b13db2fcd1172f6e3a785c159063bc54aa8c1e11b5c6ae83ad338c6ae6bd`

默认0.3、显式`--head-pitch 25`的plan仅列出上表前两项变更，候选SHA：
`818d8bc546d2265fa633203e781d53e4c26e61ff56a6a5ffc1c16f3de9b13adc`

定向测试：14 passed，10 subtests passed。随后主Agent已应用候选配置，并通过新PID/启动时间和六项ROS参数回读；
见[部署证据](../approach-distance03-20261129/report.md)。重载核验不等于实际停距已经验证。
