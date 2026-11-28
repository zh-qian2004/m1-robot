# 2026-11-29 工作日志

项目 Target：**用户叫一声机器人，机器人能主动靠近用户。**

## 当前结论

**有问题。** 2026-11-29 00:18 后用户将当前完成标准调整为实验室 MVP：单人位于机器人正前方，在 Agent 交互中唤醒机器人并说“过来”后，机器人明显前进一小段即可；安全性、鲁棒性和完整导航不阻塞第一版。机器人已经离开充电桩并装车，软件实现与唤醒链修复已发布；当前只差一次“唤醒 → 过来 → 位移 → 自动停止”的现场确认。

## 已完成

### Agent 交互中的“靠近我”MVP

- 新增前台工具 `m1_approach_caller`，把“过来”“靠近我”“到我这里来”绑定为一次固定 `1500 ms` 的 `move_forward`，随后由 Dashboard 自动停止。
- 工具结果明确记录 `scope=single_caller_directly_ahead`、`localization_used=false` 和 `precise_arrival_confirmed=false`，不把实验室演示描述成自主定位导航。
- 当前多传感器闭环工具 `m1_approach_person` 改为显式环境变量 opt-in，不再与 MVP 意图竞争。
- 同步了当前 Qwen Agent 的 M1 工具接口，修复旧 bundle 覆盖新主程序后缺少 `observeGatewayEvent()` 的发布兼容问题。
- 修复 `sync-edge.ps1` 在 Windows PowerShell 5.1 下使用新版 SHA-256、UTC 日期和无 BOM JSON API导致无法发布的问题。
- 修复运动预检读取完整 Dashboard 状态超过 24 KB 后被截断、进而永远得到 `charging_state_unknown` 的问题；新增内部 `locomotionState()`，普通状态工具仍保留原大小限制。
- 本地定向测试 `3 passed`；最终部署版本 `edge-20261128-165331-fa27703-8add1ed3`，端侧 Gateway 与 Qwen 后台均为 `ready`。
- 部署冒烟确认 `m1_approach_caller` 已注册。机器人当前在充电桩上，调用明确返回 `robot_charging`，没有发送运动。
- 下一步唯一现场事项写入 [`FIELD_TODO.md`](../../../FIELD_TODO.md)：移出充电桩、装上轮式底座、站在正前方说一次“过来”，反馈是否移动。

### 唤醒服务发布依赖恢复

- 首次 MVP 发布后用户报告无法唤醒；日志直接定位为 `Cannot find module 'sherpa-onnx'`，并非麦克风、Gateway 或模型离线。
- 根因是端侧精简 bundle 的 `package.json`/锁文件遗漏了唤醒运行依赖；补回固定版本 `sherpa-onnx 1.13.8`。
- 发布同步从只复制 `*.mjs` 改为同时复制 M1 的 `*.py`，修复 `display-text-worker.py` 同步遗漏。
- 新版本安装 182 个运行包后成功激活；Agent 日志确认 `text_display ready`、`wake_word waiting`，未再出现当前版本的模块缺失错误。

### 唤醒原生后端发布配置恢复

- 用户再次报告无法唤醒时，麦克风、8093 输入、Gateway 和 Agent 进程均在线，但运行进程环境中没有任何 `M1_WAKE_*` 变量；根因是本仓库的边缘 bundle 用旧 `m1-robot.config.edge.json` 覆盖了开发仓库的新配置。
- 将 `M1_WAKE_WORD_PYTHON`、`M1_WAKE_ASR_MODEL_DIR`、唤醒开关和中文实时输入配置同步回可复现 bundle；首次发布随即暴露同步器只复制 `.mjs/.py`、漏掉原生 ASR 必需的 `wake-asr-onnxruntime.conf`，已将该文件加入发布清单。
- 最终激活版本 `edge-20261128-172549-fa27703-0bf4e830`。截至 01:32，原生 Python worker 持续运行，监督器 `healthy`，检测器 `ready=true`、ASR 兜底 `fallbackReady=true`、`lastError=null`、`restarts=0`。
- 用机器人自扬声器播放一次“你好M1”只触发了 ASR 兜底调用，没有产生唤醒；由于机器人自身回声抑制会改变/抑制这一路信号，该结果只证明兜底链实际工作，不能作为外部真人唤醒的正负验收。

### 扬声器音量策略与启动恢复

- 将 Agent 和 Dashboard 的听感音量范围从 `0–35%` 调整为 `0–60%`；实机映射确认 `60%=-5 dB`。
- 设置 `startup_percent=40`，实机映射为 `40%=-15 dB`；Dashboard 页面和 dB 上限同步更新。
- `ensure_media_audio.sh` 现在等待共享麦克风 PCM 新鲜度恢复后才设置 DAC，并在设置后回读校验。
- 真实重启测试首次暴露维护脚本没有传 `ALSA_CONFIG_PATH`，导致 `m1_shared_capture` 不存在、进程存活但无 PCM；已补上共享 ALSA 配置并把“新鲜 PCM”纳入成功条件。
- 修正后再次实测：`media_audio` PID `10778`，Audio Service `status=ok`，输入在线、帧年龄约 `58 ms`，DAC `40%/-15 dB`，Agent `wake_word waiting`。
- Agent 发布版本为 `edge-20261128-170647-fa27703-b18b0054`；Dashboard 备份位于 `/userdata/developer/dashboard/backups/20261129T0105-volume-policy/`。

### 厂家运动包络与障碍余量只读审计

- 确认运行中的 `audio_track_main` 明确加载厂家 FullPlan 参数文件；候选车体尺寸为 `0.32 × 0.24 m`，跟随障碍余量为 `0.25 m`。
- 确认运行中的 `joyin_navigation` 加载 costmap 参数文件；全局机器人半径为 `0.21 m`，局部半径为 `0.18 m`。
- 两套配置语义不同，未将任一配置值提升为实物外廓真值。
- 将候选值、配置路径、SHA-256 和运行进程加载证据写入静态 profile 生成器，同时保持 `verified=false`。
- 相关 profile 生成器与路线审计定向回归：`10 passed`。
- 全程只读，未发送 ROS、头部或底盘命令。

证据：[几何运动配置只读审计](../../../artifacts/geometric-motion-config-audit-20261129/report.md)

### LiDAR 无效射线语义保真

- 修复 ROS 适配层把 `+∞`、NaN 和越界值全部压成同一种 `None` 的信息丢失。
- 新快照分别输出有限命中、正无穷和未知射线的计数与索引；正无穷的空闲语义仍标为未验证。
- 部署 SHA-256：`approach_ros.py=31e1087e5d540ebea6a8b064bcb54ccfd280ed02fac6047d2ef33ff44b93d91f`。
- 机器人备份：`/userdata/developer/dashboard/backups/20261129T000858-scan-ray-classification/`；新 Dashboard PID `10971`。
- 实机新鲜扫描样例：序号 `465`、449 个有限命中、0 个正无穷、1 个未知射线（索引 265）。
- Dashboard 完整回归：`341 passed, 8 skipped, 31 subtests passed in 23.04s`。
- 控制器保持 `idle`，左右轮速度均为 0。

### 视觉序列偏移跨 epoch 审计

- Vision Service 新增锚点偏移、相邻间隔和最近锚点诊断，但固定输出 `extrapolation_authorized=false`。
- 部署 SHA-256：`ros_runtime.py=af27cddc033af48a05d6238a441fbdeaacbb8e8c302cc9b4e1662f77adeaf9b5`；Vision PID `16684`。
- 当前运行时尾部 18 个锚点均为 `+79`，相邻间隔一致；没有因此启用外推。
- 新增可复用 `audit-sequence-mapping.py`，跨三份轮转日志解析 2578 个锚点和 5 个 epoch。
- 审计发现偏移跨 epoch 为 `+34/+82/+76/+78/+79`，部分重置阶段出现数百个不同偏移；最新 epoch 也有 2 次间隔不一致。
- 结论：继续只接受厂家精确锚点，保留 `vision_capture_timing_unverified`。
- Vision Service 回归：`37 passed`。

证据：[视觉序列映射跨 epoch 审计](../../../artifacts/vision-sequence-mapping-audit-20261129/report.md)

