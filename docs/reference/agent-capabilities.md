# Agent 功能清单

本页按用户能提出的任务归类，以仓库端侧配置、工具注册和执行实现为依据。实际运行还依赖机器人状态、厂家服务、模型凭据及配置。

工具如何被模型选择、前后台怎样协作、执行结果如何回到对话，见[Agent 交互与设计](../architecture/agent-design.md)。

实时前台处理对话与直接工具调用，后台 Agent 处理开放任务和绘图。默认启动器为后台接入 `m1-robot` 和 `m1-image` 两个 MCP。相关入口见 [main.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/main.mjs)、[start.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/start.mjs)和[端侧配置](../../deploy/audio-agent-edge/bundle/examples/m1-robot/m1-robot.config.edge.json)。

## 语音

### 语音交互

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 本地唤醒 | “你好小麦” | 发布包应用唤醒词补丁后使用此名称，唤醒检测在机器人端执行 |
| 连续对话 | 唤醒后继续交谈 | 端侧配置使用全双工输入，语音由实时模型处理 |
| 播报打断 | 在播报中插话 | 模型的中断事件会取消当前音频输出 |
| 语音休眠 | “进入休眠”“先别听了” | `m1_sleep` 暂停语音交互，仍可用唤醒词唤醒。默认空闲 60 秒自动待机。运动停止使用 `m1_stop` |
| 音量调整 | “音量调到百分之三十” | `m1_set_volume`，范围 0–60% |
| 查询讲话原文 | “我刚才说了什么”“刚才数到多少” | `m1_get_utterance` 查询指定或最近的讲话轮次，可按原话片段检索。结果需要有效转写 |
| 厂家语音交互命令 | 按可用动作目录选择 | `m1_execute_action` 可调用厂家命令模式、语音模式、混合模式、“我在”和禁言命令 |
| 文字播报 | 在 Dashboard 网页输入文字 | Dashboard 通过音频服务合成语音并交给机器人扬声器播放 |

当前对话连接配置的实时模型服务。音频服务负责麦克风输入、播放与打断，TTS 服务也供 Dashboard 使用。唤醒输出预连接和加载状态属于对话过程中的内部处理。

实现位置见[唤醒词补丁](../../deploy/audio-agent-edge/overlays/wake-word-name.patch)、[音频桥接](../../deploy/audio-agent-edge/bundle/examples/m1-robot/audio-service-bridge.mjs)和[讲话轮次查询](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-identity.mjs)。

### 声源与声纹

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 查询声源方向 | “声音从哪边来” | `m1_locate_sound` 返回方位、数据年龄和可用性，依据有效观测回答 |
| 自动朝声源转头 | 对话时朝说话方向看 | Dashboard 的 `sound_gaze` 控制头部，默认启用。声源用于头部引导与找人线索 |
| 查询听取目标 | “现在只听谁”“锁定的是谁” | `m1_get_listening_target` 读取当前持续生效的统一说话人目标；它不判断当前语音是谁说的 |
| 设置听取目标 | “只听小张说话”“只对小张的声音转头”“恢复听所有人” | `m1_set_listening_target` 按已登记档案设置或清除统一目标。设置后只有目标本人的后续语音能进入对话并驱动带方位的声源转头；唤醒词检测位于门控外，任何人都可以唤醒机器人 |
| 查询说话人 | “我是谁”“刚才是谁在数数” | `m1_get_speaker` 查询当前、上一轮或指定轮次的身份。仅 verified 结果用于确认姓名 |
| 绑定姓名 | “我叫小明”“以后叫我小明” | `m1_bind_speaker_identity` 将本人自报姓名与对应轮次的声纹证据关联，bound 表示已绑定 |
| 管理声纹档案 | “登记我的声音”“列出声纹档案”“删除这个档案” | `m1_manage_speaker` 提供注册、取消注册、列出和删除操作 |
| 自动登记与完善声纹 | 在身份服务启用后处理合格语音样本 | 单轮 ≥800 ms 的高质量陌生语音按说话人聚类；同一候选满 5 段且累计 ≥5 s 后自动注册。不同说话轮次的 PCM 不会拼接 |

工具注册与身份服务就绪分别检查。仓库的 `run-input.sh` 默认使用 `auto`，当前 `x5_bpu_campplus` 配置会进入 `identity` 模式；设备必须提供 BPU 模型、`libdnn.so` 和 Fbank Python 模块。模型不可用时，工具仍可能注册，但身份服务不会就绪。准确率以独立标注样本验收为准。

实现位置见[说话人身份与听取目标](../architecture/speaker-identity-and-listening.md)、[声纹配置](../../audio_service/config/speaker.json)、[声源转头](../../dashboard/src/sound_gaze.py)和[Agent 声纹客户端](../../deploy/audio-agent-edge/bundle/examples/m1-robot/speaker-identity.mjs)。

## 视频

### 视觉感知

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 查询视觉状态 | “视觉检测正常吗” | `m1_get_vision_status` 查询视觉服务、检测模型和结果流 |
| 定位画面中的人员 | “你看到人了吗”“人在画面哪边” | `m1_locate_people` 按需启动检测，返回短时跟踪编号、二维位置、跟踪状态和移动方向 |
| 查看相机画面 | 打开 Dashboard 的相机面板 | Dashboard 在有浏览器观看者时按需订阅相机，并通过 MJPEG 流提供连续画面。Agent 的人员查询工具返回结构化结果 |

人员结果来自厂家视觉及本地短时跟踪。工具报告画面位置，距离由专门的厂家靠近链处理。目标丢失、结果过期或跟踪未确认时，工具返回相应状态。

Dashboard 提供相机画面接口，当前 M1 Agent 默认工具只接入上述人员结果。摄像头截图、通用看图问答、OCR 和连续视频理解尚未接入 Agent。

实现位置见[视觉服务](../../vision_service/src/main.py)、[人员跟踪](../../vision_service/src/processors/person_tracking.py)和[Agent 视觉客户端](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs)。

## 运动

### 运动与动作

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 方向移动 | “前进一下”“往左挪一点” | `m1_move` 支持前后、左右平移、原地左右转。默认限时最长 3 秒，轮式小车模式拒绝原地左右转 |
| 按距离移动 | “前进半米” | `m1_move.distance_m` 支持前后移动 0.05–3 米，依据轮里程增量停止。换算比例仍待实车标定，实际位移需量测 |
| 身体、头部和手臂动作 | “挥挥手”“弯腰”“手臂复位” | `m1_execute_action` 从能力表选择动作。默认身体动作包含弯腰、直腰、抬头、头部复位、挥手和手臂复位 |
| 连续动作 | “先挥手，再把手臂复位” | `m1_execute_sequence` 接收 2–8 步动作及限时移动。前一步确认完成后继续，失败终止余下步骤 |
| 上下轮式底座 | “上车”“下车” | `m1_mount_cart`、`m1_dismount_cart` 检查装车和充电状态后发起厂家动作 |
| 返回充电桩 | “回充电桩” | `m1_return_to_charging_dock` 发起厂家回充流程，需要处于轮式底座模式 |
| 离开充电桩 | “离开充电桩” | `m1_leave_charging_dock` 检查底座和在桩状态后发起离桩动作 |
| 呼叫后靠近 | “过来”“靠近我” | `m1_approach_caller` 绑定本轮上下文，默认按当前视野模式提交任务，等待厂家目标后由 FullPlan 执行 |
| 召唤结果反馈 | 任务到达、中断或取消后 | `ApproachLifecycle` 观察同一任务的终态并送回语音会话。只有确认到达才播报到达，停稳未确认时会明确说明 |
| 停止运动 | “停下”“别动” | `m1_stop` 停止当前普通运动并收尾相关任务 |
| 紧急停止 | “紧急停止” | `m1_emergency_stop` 触发急停并收尾动作序列、靠近和头部跟随 |
| 查询执行结果 | “刚才的动作完成了吗” | 普通运动使用 `m1_get_motion_status`，组合动作使用 `m1_get_sequence_status`，靠近任务使用 `m1_get_approach_caller_status`。后台另有 `m1_wait_for_motion` 等待运动终态 |
| 查询动作列表 | “你现在能做哪些动作” | `m1_list_actions` 返回 Dashboard 的动作目录，具体动作还需通过 Agent 的准入筛选 |
| 厂家头部追踪 | 使用 Dashboard 网页的开关和暂停按钮 | Dashboard 调用厂家头部追踪，底盘靠近任务有自己的入口 |

默认动作目录中的 `get_up` 需要确认，会被 Agent 通用动作筛掉。厂家演示模式、自我介绍、开心互动、进入跟随等命令默认关闭。底座与回充由专用工具处理。

**主动靠近 V2 尚未通过实机验收。** 适用范围为平整空旷实验室内、机器人前半球的一名静止呼叫者。`m1_approach_caller` 使用厂家视觉目标和 FullPlan，停止目标为 0.50 米。`searching` 表示正在确认目标，`moving` 表示已观测到移动。只有任务到达且确认停稳后，Agent 才能报告完成。前左、正前、前右三处均需独立验证。详见[靠近链路](../architecture/caller-prelock-v2.md)。

实现位置见 [robot-tools.mjs](../../deploy/audio-agent-edge/bundle/examples/m1-robot/robot-tools.mjs)、[动作目录](../../dashboard/config/vendor_commands.json)和[运动控制](../../dashboard/src/motion_control.py)。

## 其他交互

### 屏幕与绘图

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 显示文字 | “屏幕上显示欢迎光临” | 前台 `m1_show_text`，支持中英文、自动换行、字号、文字颜色、背景颜色和显示时长。后台图片 MCP 也提供文字工具 |
| 生成图片 | “画一只在月亮上的小猫” | 前台交给后台，调用 `m1_draw_image` 生成图片并保存到机器人，可用 `display=false` 仅生成保存 |
| 图片上屏 | “把刚才的图再展示一次” | `m1_draw_image` 默认请求显示，`m1_show_image` 重新展示生成图片目录内的文件。生成结果和屏幕提交结果分别返回 |
| 状态表情 | 随聆听、思考、说话和休眠状态切换 | `ExpressionBridge` 提交交互状态，机器人端表情服务通过 `/emoji/index` 更新头部屏幕 |
| 对话表情 | 随对话内容选择表情 | 配置表情决策模型后，视觉服务可根据用户和助手的文本选择开心、惊讶等表情 |

端侧 Agent 向视觉服务的 `/api/expression` 提交表情状态，文字和图片上屏也会读取其屏幕占用状态。Agent 发布包自带默认中文字库，可通过 `M1_DISPLAY_FONT` 指定其他字体。[机器人部署](../deployment/robot.md#4-发布-agent)

图片生成依赖网络和具备相应模型权限的凭据，可通过 `M1_IMAGE_API_KEY` 指定。生成和保存图片的路径已接入，显示还依赖上述表情接口、ffmpeg 和厂家 LCD 服务。默认 Agent 未注册手动情绪设置工具。

实现位置见[图片 MCP](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-mcp.mjs)、[图片生成](../../deploy/audio-agent-edge/bundle/examples/m1-robot/image-generation.mjs)、[文字渲染](../../deploy/audio-agent-edge/bundle/examples/m1-robot/text-renderer.mjs)、[文字显示](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-text-worker.py)、[图片显示](../../deploy/audio-agent-edge/bundle/examples/m1-robot/display-generated-image.py)和[表情客户端](../../deploy/audio-agent-edge/bundle/examples/m1-robot/expression-bridge.mjs)。

### 任务与日常助理

| 能力 | 用户指令示例 | 工具与执行范围 |
| --- | --- | --- |
| 搜索公开信息 | “查一下这个问题的最新资料” | `web_search`，默认搜索 provider 为 so360，依赖网络 |
| 阅读网页 | “读一下这个网址” | `fetch_url` 读取公开 HTTP/HTTPS 正文并返回引用 |
| 执行后台任务 | “帮我整理一份方案”“帮我画张图” | `spawn_thinking` 将目标交给后台 Agent，前台继续对话 |
| 查询任务 | “进展怎么样” | `get_agent_task_status` 查询进度和结果 |
| 调整任务 | “再补充这一点” | `update_agent_task` 向已有任务提交要求 |
| 取消任务 | “取消这个任务” | `cancel_agent_task` 取消后台执行。运动停止使用 `m1_stop` |
| 查询时间 | “今天星期几”“现在几点” | `get_current_time` 使用客户端时区，端侧默认 Asia/Shanghai |
| 提醒 | “十分钟后提醒我喝水”“每天九点提醒我” | `schedule_reminder` 支持单次、每天、每周和工作日提醒 |
| 定时执行任务 | “每天九点帮我查天气并告诉我” | `schedule_reminder` 的任务模式在指定时间交给已配置的后台 Agent 执行 |
| 管理清单 | “把牛奶加入购物清单”“看看待办事项” | `notes` 创建、查看、添加和删除条目，也可清空或删除命名清单 |

后台任务依赖已配置的后台模型，端侧部署使用 Qwen Code。定时执行需要 Gateway 与调度器运行，到时播报需要语音交付链路可用。涉及机器人持续动作的开放目标由后台结合观察、限时动作和完成状态执行，其完成情况按具体任务验收。

实现位置见[前台工具目录](../../deploy/audio-agent-edge/bundle/server/src/frontend/frontend-tools.mjs)、[任务工具](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/features/agent-task-tools.mjs)、[提醒](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/features/schedule-tools.mjs)、[清单](../../deploy/audio-agent-edge/bundle/server/src/frontend/tools/features/personal-tools.mjs)和[检索配置](../../deploy/audio-agent-edge/bundle/shared/web-search-configuration.mjs)。

### 设备状态

`m1_get_state` 查询电量、姿态、传感器及故障信息，`m1_get_vehicle_status` 查询小车、轮速、里程、电流和充电状态。运动、序列和靠近进度通过各自的状态工具查询。所有结果按当前服务反馈及数据新鲜度解释。

Dashboard 同时提供浏览器状态页、音视频概览和调试入口。接口范围见 [Dashboard](../../dashboard/README.md)，Agent 工具映射见 [DashboardClient](../../deploy/audio-agent-edge/bundle/examples/m1-robot/dashboard-client.mjs)。

### 需额外启用的能力

| 能力 | 配置与默认状态 |
| --- | --- |
| 长期个性化记忆 | 端侧配置明确将 `QWEN_AUDIO_MEMORY_CONTEXT_ENABLED` 设为 `false`。启用后还需相应 memory provider |
| 跨会话摘要回顾 | `QWEN_AUDIO_SESSION_DIGEST` 默认 `off`，启用后才开放 `recall`。本轮讲话原文查询由 `m1_get_utterance` 提供 |
| 本地知识库检索 | `QWEN_AUDIO_DOMAIN_LIBRARY` 默认 `off`，需要启用并导入资料，或配置其他 knowledge provider |
| 自动偏好学习 | `QWEN_AUDIO_PREFERENCE_LEARNING` 默认 `off` |

配置来源见[端侧配置](../../deploy/audio-agent-edge/bundle/examples/m1-robot/m1-robot.config.edge.json)和[运行时配置](../../deploy/audio-agent-edge/bundle/server/src/core/config.mjs)。新增能力的代码接入与发布步骤见[扩展指南](../guides/extend-m1.md)。
