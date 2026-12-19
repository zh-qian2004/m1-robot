# 机器人部署

此页描述当前 M1 实验室环境的部署路径。机器人需要厂家 ROS 2 中间件（`/middleware/humble`、`/app/joyin`）、`media_audio`、与厂家 ROS 包匹配的 Python 3.10、ffmpeg、Node.js 22.22.2 和 Qwen Code 0.27.2。实机靠近需要轮式底座。当前实验室设备已有厂家环境，**新设备从零安装尚未做完整实机验收**。

## 0. 核对厂家音频环境

默认[音频配置](../../audio_service/config/service.json)将 `media_audio` 放在 ROS domain 43，其余 ROS 服务使用 domain 0，由音频服务桥接并处理厂家播放事件。启动前核对设备具备这些路径，并查看**正在运行的厂家进程**是否使用 domain 43：

```sh
test -r /middleware/humble/setup.sh && test -d /app/joyin
for pid in $(pgrep -x media_audio); do
  printf 'media_audio PID %s\n' "$pid"
  tr '\000' '\n' < "/proc/$pid/environ" | grep '^ROS_DOMAIN_ID='
done
```

应看到 `ROS_DOMAIN_ID=43`。没有进程、没有该字段，或值为 0，都需要先确认厂家启动环境。[私有域补丁](../../deploy/media-audio-private-domain.patch)记录了实验室设备对厂家启动脚本和 watchdog 的更改。首次接入其他固件时，先核对脚本版本与适用性。仓库的发布命令只安装本项目，厂家启动环境需单独准备。

## 1. 在电脑上准备可追溯的源码

先提交本次需要发布的改动，确认 `git status --short` 无输出，用 `git rev-parse HEAD` 记录完整提交号，再运行[离线构建与回放](../development.md#无机器人开发环境)。从打包到部署完成，保持该提交和工作区不变。

`sync-edge.ps1` 从当前工作区组装 Agent，允许未提交改动并将其记为 `sourceDirty=true`；下方的 `git archive HEAD` 只打包已提交的三个 Python 服务。工作区有改动时，两者可能来自不同源码，不能仅凭相同 `HEAD` 认定整机版本一致。音频、视觉和 Dashboard 独立部署；`sync-edge.ps1` 只负责 Agent。

首次使用 SSH 时先手动连接一次 `ssh root@ROBOT_IP`，核对并保存设备主机指纹。发布脚本以批处理模式连接；若仓库本地存在 `.tools/robot_known_hosts`，会优先使用该文件，否则使用用户默认的 SSH known_hosts。

以下示例在仓库根目录使用 PowerShell，以 `git archive HEAD` 打包已提交的服务源码，不包含本机虚拟环境、日志或运行数据：

```powershell
New-Item -ItemType Directory -Force .tmp | Out-Null
git archive --format=tar -o .tmp/audio_service.tar HEAD audio_service
git archive --format=tar -o .tmp/vision_service.tar HEAD vision_service
git archive --format=tar -o .tmp/dashboard.tar HEAD dashboard
ssh root@ROBOT_IP 'mkdir -p /userdata/developer'
scp .tmp/audio_service.tar .tmp/vision_service.tar root@ROBOT_IP:/userdata/
scp .tmp/dashboard.tar root@ROBOT_IP:/userdata/developer/
```

在机器人上解包到脚本约定的目录：

```sh
tar -xf /userdata/audio_service.tar -C /userdata
tar -xf /userdata/vision_service.tar -C /userdata
tar -xf /userdata/developer/dashboard.tar -C /userdata/developer
chmod +x /userdata/audio_service/scripts/*.sh \
  /userdata/vision_service/scripts/*.sh \
  /userdata/developer/dashboard/scripts/*.sh
```

每次解包后执行上面的 `chmod`，其中也包括服务内部直接调用的子脚本。解包会覆盖同名文件并保留旧目录中的其他文件。升级前保留运行配置和可回退版本。

## 2. 首次准备 Python 环境和凭据

以下命令在机器人上运行。厂家 Python/ROS 包依赖系统环境，实际路径以设备为准：

```sh
mkdir -p /userdata/developer/audio-agent/config /userdata/developer/audio-agent/data /userdata/developer/audio-agent/logs /userdata/developer/audio-agent/releases /userdata/developer/audio-agent/run/uploads /userdata/developer/audio-agent/runtime /userdata/developer/audio-agent/scripts
chmod 700 /userdata/developer/audio-agent/config /userdata/developer/audio-agent/data /userdata/developer/audio-agent/run
python3 -m venv /userdata/audio_service/.venv
LD_LIBRARY_PATH=/middleware/pub/lib /userdata/audio_service/.venv/bin/pip install \
  -r /userdata/audio_service/config/requirements.txt \
  -r /userdata/audio_service/config/speaker-requirements.txt numpy websockets==15.0.1
LD_LIBRARY_PATH=/middleware/pub/lib /userdata/audio_service/.venv/bin/python -c 'import numpy, websockets, sherpa_onnx'
python3 -m venv --system-site-packages /userdata/vision_service/.venv
/userdata/vision_service/.venv/bin/pip install -r /userdata/vision_service/config/requirements.txt
python3 -m venv --system-site-packages /userdata/developer/dashboard/.venv
/userdata/developer/dashboard/.venv/bin/pip install -r /userdata/developer/dashboard/config/requirements.txt
```

音频输入和 Agent 的原生唤醒共用音频虚拟环境。上面的导入检查应以退出码 0 结束。如果 `sherpa-onnx` 安装失败，先核对设备架构、Python ABI 和对应 wheel。

仓库默认声纹配置使用 X5 BPU。部署前还需确认厂家环境可加载 `libdnn.so`，在音频虚拟环境安装提供 `kaldi_native_fbank` 导入名的 Fbank 包，并把转换后的 CAM++ 模型放到 `/userdata/audio_service/models/speaker/campplus-x5-bpu-200.bin`。模型二进制不进入 Git。完成后执行：

```sh
LD_LIBRARY_PATH=/middleware/pub/lib /userdata/audio_service/.venv/bin/python -c 'import ctypes, kaldi_native_fbank; ctypes.CDLL("libdnn.so")'
test -f /userdata/audio_service/models/speaker/campplus-x5-bpu-200.bin
```

从 [Node.js 官方发行包](https://nodejs.org/en/download)取得与机器人架构兼容的 Node.js 22.22.2，核对官方校验值后放到 `/userdata/developer/audio-agent/runtime/node/`，并确认 `/userdata/developer/audio-agent/runtime/node/bin/node --version`。在该 Node 环境中安装本项目固定的 [Qwen Code](https://github.com/QwenLM/qwen-code/blob/main/docs/users/quickstart.md) 版本：

```sh
base=/userdata/developer/audio-agent
PATH="$base/runtime/node/bin:$PATH" npm install --prefix "$base/runtime/qwen-code-0.27.2" --no-audit --no-fund @qwen-code/qwen-code@0.27.2
test -f "$base/runtime/qwen-code-0.27.2/node_modules/@qwen-code/qwen-code/cli-entry.js"
```

将音频服务的 `DASHSCOPE_API_KEY` 写入 `/userdata/audio_service/config/runtime.env`，将 Agent 的 `QWEN_AUDIO_REALTIME_API_KEY` 写入 `/userdata/developer/audio-agent/config/edge-credentials.env`；若后台使用独立凭据，还需在后者设置 `QWEN_AUDIO_AGENT_BACKEND_API_KEY`。文件格式为每行 `NAME=value`。凭据只保存在机器人上，设置后运行：

```sh
chmod 600 /userdata/audio_service/config/runtime.env /userdata/developer/audio-agent/config/edge-credentials.env
```

如需让表情服务根据对话内容选择表情，将具备配置模型权限的 `DASHSCOPE_API_KEY` 写入设备的 `/userdata/vision_service/config/decision.env` 并设置权限 `600`。表情服务通过工作区的 OpenAI 兼容 `/chat/completions` 接口请求严格 JSON 决策；端点、模型和有界超时统一配置在 `vision_service/config/service.json`。用已安装的 Node 准备表情服务的可信证书 bundle。聆听、思考和休眠等交互状态的表情切换可独立运行。

```sh
bash /userdata/vision_service/scripts/prepare_expression_ca.sh
```

不得把凭据提交到仓库或粘贴到公开日志。首次安装 Node、Qwen Code 与系统开机守护的旧环境记录在[端侧历史笔记](../history/service-notes/audio-agent-edge-2026-12-06.md)；该记录是具体设备快照，需按目标设备核对。

## 3. 启动独立服务

在机器人上按以下顺序启动并检查状态：

```sh
/userdata/audio_service/scripts/run.sh
/userdata/audio_service/scripts/status.sh
/userdata/vision_service/scripts/run.sh
/userdata/vision_service/scripts/status.sh
/userdata/developer/dashboard/scripts/run.sh
/userdata/developer/dashboard/scripts/status.sh
```

各进程默认监听机器人本机。逐项访问下表地址，检查 JSON 中的状态与所需数据是否就绪。音频的 `status.sh` 主要检查 8091，Agent 还需要独立的 8093。

| 进程 | 健康检查地址 | 检查项 |
| --- | --- | --- |
| 音频主服务 | `http://127.0.0.1:8091/api/health` | ROS、`media_audio_bridge`、`vendor_events` 和输出状态 |
| 音频输入 | `http://127.0.0.1:8093/api/health` | `status: ok`、`input.online: true` |
| 声纹身份 | `http://127.0.0.1:8093/api/speakers/status` | `ready: true`、`phase: ready`、BPU provider 与档案数量 |
| 声源定位 | `http://127.0.0.1:8095/api/health` | 声源定位进程及采集状态 |
| 视觉 | `http://127.0.0.1:8092/api/health` | ROS 和处理器状态 |
| 屏幕表情 | `http://127.0.0.1:8092/api/expression` | `owner: vision_service`，以及发布、观测与厂家占用状态 |
| Dashboard | `http://127.0.0.1:8080/api/health` | ROS 与控制状态 |

需要排障时查看对应服务的 `logs/`，音频输入另有 `logs/input_console.log`。按仓库当前默认配置，`auto` 会选择 X5 BPU 身份模式；模型或运行库缺失时身份服务不会就绪。声纹模型、持续听取目标与实时门控的关系见[说话人身份与听取目标](../architecture/speaker-identity-and-listening.md)。

## 4. 发布 Agent

在电脑的仓库根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

每次执行都会重新组装 Agent、校验文件并运行离线回放；`-Deploy` 不会直接复用之前离线构建的压缩包。两个参数的远端行为如下：

| 参数 | 远端行为与结果 |
| --- | --- |
| `-CheckRemote` | 读取活动版本名和清单。输出 `Source versions are synchronized.` 表示清单字段一致；输出 `Source versions differ.` 表示不同或缺少版本清单。两种情况都可能以退出码 0 结束，不能仅用退出码判断是否同版 |
| `-Deploy` | 若清单字段一致，直接返回；否则上传发布包与共享控制脚本，校验压缩包和文件哈希、安装依赖，再切换活动版本并检查启动。成功输出 `Published and activated:` |

启动检查验证 Gateway 和 Qwen 后端就绪，不覆盖唤醒、视觉、动作或靠近的实机功能。首次安装无需预设旧版本，升级失败的具体恢复范围见下文。机器人端管理命令：

```sh
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
bash /userdata/developer/audio-agent/scripts/edge-service.sh stop
bash /userdata/developer/audio-agent/scripts/edge-service.sh start
```

首次启动时，原生唤醒会下载并校验 [KWS 模型](../../deploy/audio-agent-edge/bundle/shared/wake-word/model-manager.mjs)，默认缓存于 `/userdata/developer/audio-agent/data/cache/models/wake-word/`。缓存为空时设备需能访问模型下载源。启动后查看 Dashboard 的 `GET /api/audio/agent/status`，确认 Agent 在线，待机时 `connector.wake_word.state` 为 `waiting`。若持续为 `loading` 或报告 `error`，核对模型下载和上述 Python 导入检查。

Agent 启动后可通过 `GET http://127.0.0.1:8092/api/expression` 核对表情状态。文字和图片上屏也用此接口检查屏幕占用。发布包自带中文字体，`M1_DISPLAY_FONT` 可用于覆盖默认路径。单独生成并保存图片可使用后台 `m1_draw_image` 的 `display=false`，需相应模型凭据。[屏幕与绘图](../reference/agent-capabilities.md#屏幕与绘图)

电脑远程查看 Dashboard：`ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 root@ROBOT_IP`，然后打开 `http://127.0.0.1:8080`。端口转发只影响查看，不替代服务状态检查。

### 核对版本与回退

机器人上的 Agent 发布包保存在 `/userdata/developer/audio-agent/releases/`；活动版本名写在 `run/active-release`。发布名格式为 `edge-YYYYMMDD-HHMMSS-<提交前7位>-<内容哈希前8位>`，时间使用 UTC。同一份源码多次构建会有不同时间名，应通过清单比较内容。

| 清单字段 | 含义 |
| --- | --- |
| `sourceCommit` | 构建时本仓库的完整 Git 提交号 |
| `sourceDirty` | 构建时工作区是否有改动；`true` 时提交号不足以复现包内容 |
| `sourceTreeSha256`、`files` | 组装后发布文件的总哈希、各文件路径与 SHA-256；不涵盖包外的运行环境 |
| `qwenUpstreamCommit` | 内置 Qwen 运行时的上游来源提交；本项目部署版本仍由 `sourceCommit` 和包内容识别 |

`-CheckRemote` 比较本地与远端清单的 `sourceCommit`、`sourceDirty` 和 `sourceTreeSha256`，不重新计算机器人上实际文件的哈希，也不检查其他服务或运行状态。在机器人上查看活动版本、单独校验包内文件，并列出可用发布目录：

```sh
base=/userdata/developer/audio-agent
active=$(cat "$base/run/active-release")
printf 'active release: %s\n' "$active"
grep -E '"(sourceCommit|sourceDirty|sourceTreeSha256)"' "$base/releases/$active/release-manifest.json"
"$base/runtime/node/bin/node" "$base/releases/$active/verify-release.mjs" "$base/releases/$active"
ls -1 "$base/releases"
```

自动恢复仅发生在**切换新包后的启动检查失败**时：脚本恢复旧活动版本名并尝试重启旧包；首次安装没有旧包时，移除活动版本记录。安装阶段失败尚未切换活动包。启动成功后的运行故障不会自动切回旧包；若已启用 supervisor，它只尝试重启当前活动包。

回退只切换 Agent 发布目录。`-Deploy` 在安装前已覆盖共享 `scripts/` 下的控制脚本；这些脚本以及 `config/`、`data/`、Node/Qwen Code、Python 环境和其他服务都不会随包回退。旧包仍使用当前共享环境，升级前需保存此次会更改的脚本、配置与依赖版本，避免将“切回旧包”理解为恢复整机快照。

需要手动回退时，从上方列表中选取仍保留且已安装依赖的 `edge-*` 旧包，将完整发布名填入下列变量，再在机器人上执行；历史 `candidate-*` 目录不被当前激活脚本接受：

```sh
previous_release='替换为要恢复的完整 edge-* 发布名'
bash /userdata/developer/audio-agent/scripts/activate-release.sh "$previous_release"
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
```

激活脚本会校验旧包、切换活动版本并检查启动；若指定的包已经是活动包，则直接返回。`status` 应显示运行进程以及 `gateway: ready`、`backendReady: true`；仅看到退出码 0 不能证明在线，因为停止状态也可能正常返回。随后仍需核对唤醒状态、各服务健康和所需功能。

音频、视觉和 Dashboard 解压到固定目录，没有自动发布号或自动回退。升级前保存旧服务文件、运行配置和依赖版本；恢复时先停止对应服务，再恢复旧文件与配置、处理版本间新增或删除的文件和依赖差异，然后重新启动并检查健康。单纯把旧压缩包覆盖解压到新目录，可能留下新版本文件。

### 保存整机部署记录

每次部署记录设备、时间和下表；未更新模块填写原有实际版本，无法确认则填“未知”。记录保存在本地运维记录中，包含设备地址或运行配置的内容不直接提交到公开仓库。

| 模块 | 实际源码提交 | Agent 发布名 / 其他服务旧包位置 | 配置、依赖变更与验证结果 |
| --- | --- | --- | --- |
| Agent | 待填 | 待填 `edge-*` 发布名 | 启动、唤醒与功能检查 |
| 音频服务 | 待填 | 待填 | 8091、8093 健康与相关功能 |
| 视觉服务 | 待填 | 待填 | 8092 健康与所需视觉数据 |
| Dashboard | 待填 | 待填 | 8080 健康与所需控制功能 |

这份记录共同描述整机部署状态；Agent 清单只能追溯 Agent 包。当前发布脚本不创建 Git tag 或 GitHub Release；对外开源准备见[对外发布检查](../open-source-release.md)。

## 5. 实机验收范围

在前左、正前、前右分别记录本轮呼叫、厂家 polar、FullPlan 反馈、车轮速度和物理停止距离。配置目标为 0.50 米；未经实机证据，不将离线回放写成 V2 成功。目标丢失时必须独立停止。[当前现场 TODO](../../FIELD_TODO.md)
