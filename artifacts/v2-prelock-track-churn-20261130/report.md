# 前左实测：预锁阶段视觉 track 再次重编号

- 时间：2026-11-30 01:48（Asia/Shanghai）
- operation：`3571a17f42ee4deca1b663ece6c513b4`
- 结论：入口已修复，讲话成功绑定并创建靠近任务；失败发生在人员预锁，FullPlan未启动，底盘未移动。

## 现场证据

- 唤醒成功，模型实际调用`m1_approach_caller`；工具执行约9.7秒。
- 命令讲话绑定到`voice-1795974503484-3`和`speaker-097c0074529e-389`。ASR文本误写为“一号AV”，但模型工具参数仍为“用户要求到我这边来”。
- 当前画面在头部约`0.3°/-28.2°`看到唯一人物track `1226`。
- 校准居中把头部转到约`32.9°/-28.03°`，新鲜唯一人物为同一epoch的track `1233`；搜索共耗时约6.64秒。
- polar准备期间视觉track再次变化，旧预锁要求编号绝对不变，终态为`blocked/head_search_target_changed`。
- 厂家polar在01:48:32–34持续报告`has_face=false`、`distance=-1`；该阶段尚未通过仓库人员预锁，不能据此单独判定FullPlan后端失败。
- 最终`distance_travelled_m=0`，左右轮速为0，机器人保持停止。

## 修复

在单人前半球开发范围内，允许搜索完成后发生一次可审计的稳定tracker重编号，但必须同时满足：

- 同一tracking epoch；
- 连续至少3个独立帧，跨度至少150 ms；
- 每帧只有一个confirmed person，且新track保持一致；
- 头部yaw/pitch窗口各不超过1°；
- 校准到`base_link`后的人员方位与原搜索方向最大误差不超过5°。

任一条件不满足仍返回`head_search_target_changed`。软件回放中的真实换人场景改为物理方位偏离，继续全部阻断。

## 厂家 polar 启动窗口复核

继续比对厂家`face_landmarks.log`、`multitask_detector.log`和`audio_track.log`后，原先“polar依赖人脸”的
解释被更正：历史有效帧`1.803 m/27.186°`自身也是`has_face=false/head_pose_valid=false`，因此这两个
布尔值不是有效polar的必要条件。

本次01:48窗口的差异是：转头后厂家multitask先从一个body变为两个body，准备期间没有可选中的唯一目标；
`audio_track`停止后约0.17秒，multitask才开始报告head。仓库控制器在首轮无效polar后立即释放生产器，
使这个短暂启动缺口变成确定失败。

控制器现保留`native_target_evidence.reason`，仅对`native_target_unavailable`在既有8秒静止采集期限内
继续重试并保持厂家生产器开启。`native_target_geometric_mismatch`、目标变化和其他冲突不在重试集合，
仍会立即失败关闭。

## 验证与部署

- Dashboard全量Python回归：540项通过，8项跳过。
- Agent完整链回放：16场景通过；到达正向场景保持通过，目标丢失、换人和方向变化仍阻断。
- 已部署`dashboard/src/approach_perception.py`，本机与机器人SHA-256均为`96e795dc3367afa7af373e99aaeebc771ee24d76d87523d99fb2f8ebbe037686`。
- 已部署`dashboard/src/approach_person.py`，本机与机器人SHA-256均为`1d0d029e7a2c647f0abe7b65353ccd8bd6df155a91bc3725923c9807575c326f`。
- 第二轮修复后Dashboard全量Python回归为542项通过、8项跳过；Agent完整链16场景继续通过。
- 部署后Dashboard控制器`idle`，Agent`/readyz=ready`。
