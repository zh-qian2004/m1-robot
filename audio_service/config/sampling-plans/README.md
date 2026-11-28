# 可复用声源定位采样计划

> **2026-11-28 状态：** 四方向开发录音和外部手机三轮双路时序采样已完成。现阶段默认复用已有数据，不重复采集；只有新的独立验收问题无法由现有证据回答时，才新增采样计划。手机采样继续由用户运行统一交互式采集器，Agent 负责命令、维护和产物分析。

统一入口为 `audio_service/scripts/collect-localization-verification.py`。每次实验修改 JSON
计划和命令行元数据即可，无需复制脚本。采集器沿用现有 SSH 转发、六通道录音接口、
交互确认、续采和离线评估流程；不训练或切换机器人模型。

## 当前方案：手机分两组采样

**优先级调整（2026-11-27）**：停止把 `phone-grid-1m.json` 作为首要验收。当前只验证了实现和开发数据回放，1° 插值搜索步长不是实际精度，30° 模板间距也不是已验证分辨率。网格内外点在同一射线上，不能评估位置或距离分辨能力。已有首点两段保留作近距离诊断；后续优先在 1–2 m、固定高度下进行粗方向可用性测试，再逐步减小角间隔。下面两组保留为此前设计记录。两组同时改变高度和距离，结果差异不能单独归因于高度。

用户已确认机器人前方有至少 2 m 空间。麦克风离地约 0.40 m，场地标签为 `room-a-20261127`。
手机可直接打开本线程及电脑文件，因此采用本地 WAV 手动播放。无需手机连接机器人、加入同一热点、打开播放网页或安装 App。
Agent 仍通过电脑 SSH 连接机器人并使用同一采集器；现场负责手机播放/暂停与真实摆位。

| 计划 | 范围 | 声源目标高度 | 显式点位 | 录音安排 |
| --- | --- | --- | --- | --- |
| `phone-grid-1m.json` | `phone_near_field_grid`，同高基线 | 0.40 m | 8 个方格点，水平距离约 0.335/0.447 m | 16 段正样本 + 2 段环境声，共 86 秒 |
| `phone-mouth-height.json` | `phone_mouth_height_front_sector`，高处声源下的水平定位 | 1.50 m | 前方 ±15°，水平半径 1/2 m，共 4 点 | 8 段正样本 + 2 段环境声，共 46 秒 |

1.50 m 是统一的近似说话高度目标，不是已测量的用户嘴部高度。两份 JSON 的 `source_height_status`
明确表示目标仍待手机摆位确认；不能把旧电脑的摆位确认套用到手机。正式正样本采样前，现场应确认手机
机身中心实际处于目标高度；达不到时使用 `--source-height-m` 提供实际值，并重新核对完整计划。

用户已确认手机试听可播放，并接受用**手机机身中心近似声源位置**，无需识别底部扬声器或听筒。
两份计划记录 `source_position_reference=phone_body_center_approximation`、`source_extent_measured=false`，
并设置 `playback.require_effective_single_source=false`。手机发声分布、声源范围及相对机身中心的位置误差未测量，
不能据此声称已验证单个物理发声单元；手机采样不提供 `--single-source-confirmed`。
固定手机朝向和音量，各点均使用机身中心作为位置和高度参考。

同高组第一点为：相对麦克风阵列参考点投影 O，向机器人前方 30 cm、向机器人左侧 15 cm，声源高 40 cm。
机器人的头部和机身保持固定。录制时手机持续播放，音量、朝向和位置保持不变；收到暂停及下一点提示后，先停声再移动。

说话高度组只使用前方位置：

| 点位 | x：机器人前方 | y：机器人左侧为正 | 水平半径 | 方位 |
| --- | ---: | ---: | ---: | ---: |
| `front_left_1m` | 96.6 cm | +25.9 cm | 1 m | +15° |
| `front_left_2m` | 193.2 cm | +51.8 cm | 2 m | +15° |
| `front_right_1m` | 96.6 cm | −25.9 cm | 1 m | −15° |
| `front_right_2m` | 193.2 cm | −51.8 cm | 2 m | −15° |

表格为便于摆位的四舍五入值，JSON 保留完整坐标；实际摆位存在的测量误差应如实记录。
1/2 m 指 O 到声源地面投影的水平半径，不是 x 方向的移动量，也不是麦克风到手机的斜距。
口高组的 `area` 宽 1.10 m、深 4.00 m 是兼容原点居中校验的数学坐标包络；所有点都在 x>0，
不表示机器人后方场地已获确认，也不要求在后方摆位。用户已确认前方空间，每点仍须检查相应侧向位置可达。

两组必须分别创建会话、冻结计划和报告指标。高处声源组考察高俯仰条件下的水平方位定位，
不验证仰角估计能力，也不能把手机播放宽带信号的结果称为真人语音准确率。
同高小方格和前方 ±15° 两距均是限定范围，不等同于完整 360°、跨房间或整个 P0-1 验收。

### 手机计划的预览与试听

复用生成器可导出右声道试听和有限正式信号；不会连接任何设备或自动播放，也不覆盖已有文件：

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/prepare-localization-phone-audio.py
```

默认输出 `artifacts/phone-localization-signals/`。新实验需重新导出时指定新 `--output-dir`；
`--channel left` 可改为左声道，`--duration 30..120` 可设置有限时长。信号元数据包含 WAV 哈希、声道和频带。

计划预览由 Agent 执行，不联网、不播放、不录音：

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --plan audio_service/config/sampling-plans/phone-grid-1m.json --preview-plan
```

现场用手机直接打开电脑文件 [`right-probe-6s.wav`](../../../artifacts/phone-localization-signals/right-probe-6s.wav)，
播放这段 6 秒试听音；当前用户已确认可播放，无需重复辨认发声部位。外部手机模式不使用 `--test-playback`，
该选项仍用于电脑本机试听。先保持手机安静，由 Agent 录 3 秒环境声；正样本仍等待手机机身中心摆到首点后的现场反馈。

### 手机正式采集

正式信号为 [`right-noise-90s.wav`](../../../artifacts/phone-localization-signals/right-noise-90s.wav)，最长 90 秒后停止，手机不启用循环播放。
手机试听已经确认可播放，首点摆位尚待确认；不要提前播放这段正式信号，以免污染环境负样本。
Agent 录完环境声、提示开始后，现场才从头播放 90 秒文件并回复“正在播放”。
Agent 在持续播放期间采该点两段 5 秒录音，收完后提示手机暂停，再移动到下一点；每个新点重新从头播放。

Agent 可先运行以下命令并通过脚本采环境负样本，随后停在首点提示等待手机摆位与播放反馈。
正式正样本须在机身中心的位置和高度确认后开始；不得仅因为 JSON 内含目标数值就视为已经测量：

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --host 192.168.137.169 `
  --plan audio_service/config/sampling-plans/phone-grid-1m.json `
  --external-playback --signal-file artifacts/phone-localization-signals/right-noise-90s.wav `
  --source-description "用户接受手机机身中心近似声源位置；发声分布与位置误差未测量；记录设备型号、音量、朝向和支撑方式"
```

同高组结束并现场重新确认 150 cm 目标高度后，另起新会话，将 `--plan` 更换为 `phone-mouth-height.json`。
若改用另一个实际高度，启动时提供 `--source-height-m <实际米数>`；同一会话中不改变高度。
新设备、新高度和新点位均需要真实现场标签，不能继承上一会话的物理确认。

`--external-playback` 不在电脑发声，也不遥控手机。播放是否持续由现场确认，不能以电脑计时或文件哈希替代。
若手机提前停声、来电打断、改音量或位置移动，应告知 Agent 并撤回/重采该段。手机播放器暂停可立即停声；
电脑 Ctrl+C/退出仅停止采集流程，不会让手机自动暂停，远端已经提交的有限录音可能持续至该段结束。

## 电脑 1 m × 1 m 方格（保留复用）

`grid-1m.json` 适合一块总面积 1 平方米的地标、电脑内置扬声器和约 0.40 m 的麦克风高度。

- 地标中心为原点 O，代表人工选定的麦克风阵列参考点地面投影。
- x 朝机器人前方，y 朝机器人左侧；机器人朝向和头部保持固定。
- 这些方向沿用 base_link 轴约定，原点是人工设置；不声明已标定 base_link 与麦克风阵列的平移。
- 标记 `(x,y)=(±30,±15)` 和 `(±40,±20)` cm，共 8 个点。坐标是扬声器实际发声区域中心的地面投影。
  大扬声器可先用网罩发声区域中心作为可重复的参考点，不需要找小孔；各点保持参考点一致。
  尽量保持扬声器朝机器人，记录电脑摆放方向和音量。该参考点不是经过声学标定的点声源位置。
- 每点 2 段 × 5 秒，开始和结束各 3 秒环境负样本，共 18 段、86 秒录音；移动与确认另计。
- 只评估 0.335/0.447 m、四个方位、当前高度和当前设备。远距离、其他房间和完整 360° 尚需独立数据。
- `mic_height_m=0.40` 是用户确认的近似高度；`source_height_m` 需实测，建议将扬声器发声区域中心垫至接近麦克风高度。
  不会将麦克风高度自动当成声源高度。点位不便摆放时修改计划中的坐标，不能写原坐标却在别处录制。

## 预览（无联网、播放和录音）

从仓库根目录运行：

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --plan audio_service/config/sampling-plans/grid-1m.json --preview-plan
```

## 电脑试听（默认 3 秒，无机器人连接和录音）

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --plan audio_service/config/sampling-plans/grid-1m.json --test-playback
```

当前方格计划仅向右通道写入测试音，左通道是数字零；2026-11-27 用户已确认右声道断续测试音可听见。
其他设备可用 `--playback-channel left` 选择另一侧。
检查 Windows 默认输出确为电脑扬声器，先降低音量，并关闭将左右声道合并的单声道音频/空间混音。
实际发声单元取决于硬件和系统，数字单侧输出不证明只有一只扬声器。若两边都响，先解决输出路由；
若无法形成一个可标记的有效发声区域，本轮只能作为多声源探索数据，不能确认单声源位置。
无需人说话。Ctrl+C 可停止试听。

可增加 `--test-playback-duration 6` 延长为 6 秒（范围 2–15 秒，仅用于试听）。
Windows 播放器现在等待 WAV 加载就绪再计入播放过程，试听等待有限 WAV 自然结束，
不再在进程启动 3 秒后直接终止；非零退出会显示真实错误。进程正常完成仍不能替代现场听觉确认。

## 电脑正式采集

实际房间标签、声源高度和发声区域确认后，由 Agent 启动。以下 0.35 m 仅演示参数语法，
必须替换为实测的扬声器发声区域中心高度：

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --host 192.168.137.169 `
  --plan audio_service/config/sampling-plans/grid-1m.json `
  --room-label room-a-date1 --source-height-m 0.35 `
  --single-source-confirmed --source-description "以实际发声区域中心为参考点；记录设备、音量与摆放方式"
```

`--single-source-confirmed` 记录真实的现场确认，不能为了让脚本通过而猜测。
脚本每段先显示目的与坐标，用户在指定位置播放后自行按回车；录音后回车纳入、`r` 重采、`b` 返回、
`q` 保存草稿退出、Ctrl+C 中断。本机播放立即停止；已经提交的远端有限时长录音可能持续到该段结束，
默认最长 5 秒，CLI 上限 12 秒。录音前后都检查模型版本。

## 续采、输出和评估

```powershell
.test-venv/Scripts/python.exe audio_service/scripts/collect-localization-verification.py `
  --host 192.168.137.169 --resume "<第一次打印的会话目录>"
```

默认输出 `audio_service/data/localization-sessions/<UTC时间>/`；用 `--output-root` 更换新会话根目录。
目录包含 manifest、事件日志、播放 WAV、六通道原始 WAV 和 `verification-dataset.json`。
计划、两种高度、点位坐标、水平/斜距、方位/仰角、声道、WAV 哈希和模型版本随会话保存。
退出未确认的 WAV 留在目录中但不参与评估；恢复时不覆盖它们。续采读取原始冻结计划与播放信号，
拒绝修改坐标、改变高度、切换声道或模型、替换已经确认的 WAV。

仍使用 `evaluate-localization-verification.py <会话目录> --model <冻结的模型文件> --profile <匹配的噪声参考>`
离线评估。报告保留所用计划的 `scope`，手机同高组、手机说话高度组和旧电脑组分别报告，
不将小方格或前方扇区实验等同于整个 P0-1 验收完成。

扩展场地时可复制 JSON 并修改 `area`、`points`、`repeats`、`duration_seconds` 和设备描述。
只采显式列出的点，不自动生成角度与距离的笛卡尔积。原有 `--angles`/`--distances` 用法继续兼容，
但不能与 `--plan` 混用。`--preview-plan` 始终可在离线状态使用。

## 开发数据与验收数据的用途隔离

默认仍为 `verification_only`。新建开发诊断会话可显式传 `--dataset-role development`，
或使用包含 `dataset_role: "development"` 的计划；CLI 与计划用途冲突时拒绝。
开发会话使用独立 `m1-localization-development/v1` schema、`development-dataset.json` 索引、
`localization_development` manifest mode 和 `training_allowed=true`；采集器本身不训练、不提交模型。
用途、schema、manifest、计划及允许训练标记在续采时校验，不能把既有开发/验收会话互相改名混用。

新增 `phone-development-front-low.json` / `phone-development-front-high.json`：
相同前方 1 m、2 m 点位，各采 0.40 m / 1.50 m 高度，两次 5 秒重复；完整现场说明和单行命令见根目录 `FIELD_TODO.md` 的 `FIELD-LOC-04`。
同一批数据一旦用于诊断/开发，就不能作为随后修改模型的独立验收；冻结候选后再单独采验收集。

开发数据的只读对照仍复用 `compare-localization-methods.py --dataset-role development`，其余
`--session`、`--geometry`、`--bundle-dir`、`--allow-partial` 参数不变，保持原始 WAV 哈希和冻结模型校验。
该报告始终 `accuracy_claim_allowed=false`；正式 `evaluate-localization-verification.py` 会拒绝开发 schema。

## 手机固定、手动转机器人

`phone-development-rotation-2m.json` 复用同一采集器。`placement_mode: "rotate_robot_fixed_source"`
要求 development 用途和 phone_file，`fixed_source_initial_frame_m` 记录初始机器人视角下的固定手机坐标，
每点 `robot_yaw_deg` 记录相对初始朝向的手动转角（俯视逆时针为正）。坐标必须满足
`x = cos(yaw)*x0 + sin(yaw)*y0`、`y = -sin(yaw)*x0 + cos(yaw)*y0`，否则拒绝；
左右声源方位与机器人转角符号相反。metadata 保存转角及固定源坐标副本，续采冻结并校验这些字段。
预览和逐段提示强调手机不动、机器人在每段录音期间静止；不调用任何电机接口。

保持背部声孔地面投影对回同一个标记，避免绕躯干中心转导致参考点平移。
该计划的 `area` 是旋转后 base_link 坐标范围，不代表需要手机绕行的 4 m × 4 m 场地。
操作、目的、时长及单行命令见 `FIELD_TODO.md` 的 `FIELD-LOC-05`。

## 分析时排除已知污染段

原始 WAV/manifest/采集索引保留；使用 `analysis-exclusions.json` 记录操作人员说明，绑定数据索引 SHA256、
WAV SHA256、原因和 `operator_report` 来源。`compare-localization-methods.py` 自动校验并应用该文件，
报告排除前后的样本数和逐项原因；被排除片段仍检查完整性，但不进入模型回放、误输出统计或噪声基准。
其他分析/建模脚本应复用 `localization_analysis_selection.py`，不能绕过已有排除记录。
本次低/高两组只保留开头的环境声，不能据此报告收尾背景漂移。
