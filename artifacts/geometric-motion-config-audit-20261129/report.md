# 几何运动配置只读审计

日期：2026-11-29（Asia/Shanghai）  
机器人：`192.168.137.169`  
方式：SSH 只读查看进程命令行、厂家 YAML 与 SHA-256；未发布 ROS 消息，未发送底盘或头部命令。

## 结论

厂家当前运行配置提供了车体包络与障碍余量的候选值，但它们只是“运行进程加载了什么配置”的证据，不是实物最大外廓、配置实际生效或自有几何路线安全性的独立验收。因此 profile 记录候选值，继续保持 `verified=false`。

## FullPlan 配置候选

运行进程：

```text
/app/joyin/bin/audio_track/install/audio_track/lib/audio_track/audio_track_main
  --ros-args
  --params-file /app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml
```

参数文件 SHA-256：`de2bf3c9646e7aac5ce3f4da75c53425409bf67e4ab440d49a62cf4cd029b3ff`

相关参数：

- `vehicle_length_=0.32 m`
- `vehicle_width_=0.24 m`
- `wheel_base_=0.25 m`
- `follow_obstacle_clearance_=0.25 m`
- `obstacle_corridor_tol_=0.02 m`
- `stop_hold_distance_threshold_=1.35 m`

其中 `follow_obstacle_weight_=0.00` 的注释说明该“障碍物距离权重”仍是未接入的预留评分项；不能把参数文件中的所有字段都当作运行时避障保证。

## Navigation costmap 配置候选

运行进程：

```text
/app/joyin/bin/navigation/install/lib/joyin_interactor/joyin_navigation
  --ros-args
  --params-file /app/joyin/bin/navigation/install/share/joyin_interactor/param/mini_navigation_params.yaml
```

参数文件 SHA-256：`cbc3c33a98e1da597b360c95995c35faf7bf7c8a784798a0addc53a6f19bc7fa`

相关参数：

- explore/global costmap `robot_radius=0.21 m`
- global inflation radius `0.42 m`
- local costmap `robot_radius=0.18 m`
- local inflation radius `0.19 m`
- costmap 明确 `track_unknown_space=true`

两套半径不同，且 FullPlan 的矩形 `0.32 × 0.24 m` 与导航圆形包络不是同一语义。自有几何路线不能任意挑较小值；受限运动前仍需冻结一套保守包络并用实物/低速证据验证。

## 对工程状态的影响

- 已消除“完全不知道厂家配置值”的信息缺口。
- `vehicle_footprint_unverified` 和 `obstacle_clearance_unverified` 仍然保留。
- 不授权运动，不改变当前 `movement_authorized=false`。

