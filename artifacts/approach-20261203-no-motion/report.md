# 2026-12-03：当前视野优先与厂家 MCU 时间戳修复

状态：有问题。修改及部署完成，但尚无本版本前半球左/中/右靠近停止实测。

## 失败证据

- 18:58–18:59，operation `642584fc2efb47d3a4e73097486619cf` 已关联人物 122，FullPlan 接受启动。
- 搜索用时 9157 ms。早期人员已在画面内，但头部反馈 pitch=20.22°，标定要求约 -28.2°，导致 `head_pitch_not_calibrated`。
- 自研 `sound_gaze` 仍在发送 pitch=-25 的指令；人员定位和厂家 HeadOnly/FullPlan 的启动指令 pitch=+25。上次 06277fb 只改了方向判定，没有停掉自研控头及定位服务。
- Dashboard 在启动约 6.6 秒后因 `scan_unavailable` 请求停止。旧记录没有保存触发瞬间雷达数值，不能断言具体是时间戳无效、超龄还是空扫描。
- 厂家 `audio_track.log` 更早且持续报 `getOdomPose age=-4.62s`；`cmd_vel.log` 的线速度、角速度均为零。同期还有 iTOF 点云超时。
- ROS 原始订阅确认 IMU header 超前 1.45–4.47 秒，雷达落后约 107–125 ms，深度图落后约 42–98 ms。iTOF 原始数据存在；不等于厂家融合后的点云可用。
- 原厂硬件进程正常重启后，IMU 仍超前 2.93–2.99 秒。因此不是仅重启或扩大 Dashboard 门限即可解决。

原始产物在本目录 `status.json`、`vendor-audio-track.log`；原始日志/二进制按仓库规则不纳入 Git。

## 应用层修改

1. 当前视野有新鲜、唯一确认人员时，保留水平朝向，只修正定位所需俯仰。重新确认转头后的人员帧，再走现有视觉居中、LiDAR 关联与 FullPlan。无此证据仍可使用厂家 HeadOnly 及原有有限补扫。
2. 停止自研 SRP 定位服务；`/userdata/audio_service/data/localization.disabled` 阻止启动脚本再次拉起。随后按用户指出的持续转头需求，恢复 `sound_gaze` 控头线程，输入改为厂家 `/audio/kw_detect` 方向，俯仰指令改为 +25°。找人和 FullPlan 接管头部时，持续转头让出控制权。
3. 雷达独立新鲜度上限从默认 700 ms 统一为目标定位的 1000 ms；车辆反馈仍为 700 ms。扫描缺失、无效时间戳与无有效点仍会停止。
4. 停止前保存 scan/vehicle/odometry 的年龄、时间戳、序列和有效点数等数值，并保存俯仰修正记录。

本次没有新增对厂家 `/audio/kw_detect` 数值角度的外部注入或校准，也没有将任意旧声源记录当成本轮呼叫方向。快速路径复用当前头部朝向和当前视觉人员；不能把它描述成已实测的“每次声源角度都已绑定”。

## 厂家时间换算补丁

审计对象：`/app/joyin/lib/libhardware_mcu_plugin.so`，方法
`hardware_mcu_plugin::McuImpl::collectTsCalculatorFromMcuTs`。

原库包含 GPIO 同步时间路径和本机接收时间后备路径。前者结合缓存的 MCU 周期换算产生未来时间戳；只切换一次后备仍会复用周期内偏移，实测仍有未来时间戳。最终复用原库已有后备路径，逐消息重新计算接收时间，并保留原有单调性处理。

- 原始 SHA256：`b9b51028d9dd133fb816d7e793ccd126d5b070fc706a7698489cd4797cbfffe4`
- 最终 SHA256：`ca63c4a075ffb2b98d3a973bb8c0799e40816695bccc9ad291251603c51f5c3e`
- 两条 AArch64 指令替换为 NOP：文件偏移 `0x1c4c40`、`0x1c4c64`，共 8 字节。
- 可复现脚本：`dashboard/scripts/patch-vendor-mcu-clock.py`；拒绝不同固件哈希，且只生成新文件，不自动安装。
- 这使相关 MCU ROS header 表示驱动处理/接收时间，不是经过标定的物理采样时间。不能用于宣称精确采样时延或产品级时间同步。
- 该补丁作用于 MCU 共用时间换算，涉及 IMU 等 MCU 传感器；不修改传感器数值、运动控制算法或底盘命令。
- 固件升级后不能直接复用地址；需重新审计。没有实现新的声源定位或规划器。

安装前确认 approach 非活动、车辆反馈新鲜且双轮速度为零。通过原厂 watchdog 重启硬件进程加载库。备份路径：
`/userdata/developer/dashboard/backups/20261203-current-direction/libhardware_mcu_plugin.so`。
回滚时先停止接近任务，将备份复制到目标库同目录的临时文件并原子替换，再重启原厂 hardware 进程；不要直接覆盖正在映射的 ELF 文件。

## 验证及限制

- 相关 unittest：head_tracking 90 项、approach_person 50 项通过，包含“人员已可见但俯仰不符时保留 yaw、不启动 HeadOnly”和独立雷达超时/故障现场保留回归。
- 最终库实机原始订阅：470 条 IMU 消息 age=1.897–54.580 ms；43 条深度图 age=38.435–279.520 ms；40 条雷达 age=100.329–193.732 ms。未再观察到 IMU 未来时间戳。
- Dashboard 健康恢复；后续修正部署后 `sound_gaze.enabled=true`、轮询持续运行，俯仰指令为 +25°；自研定位进程停止，禁用标记生效。厂家方向事件触发真实转头仍待实测。
- 未通过伪造新呼叫启动 FullPlan，未宣称已移动、到达 0.3 m 或完成厂家融合点云恢复验证。
- 本轮应用层文件及库备份均在 `/userdata/developer/dashboard/backups/20261203-current-direction/`。
