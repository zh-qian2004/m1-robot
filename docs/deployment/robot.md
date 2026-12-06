# 机器人部署

此页描述当前 M1 实验室环境的部署路径。机器人需要厂家 ROS 2 中间件（`/middleware/humble`、`/app/joyin`）、`media_audio`、轮式底座，以及可用的 Python、ffmpeg、Node.js 22.22.2 和 Qwen Code 0.27.2。端侧脚本假定 Node 在 `/userdata/developer/audio-agent/runtime/node/bin/node`，Qwen Code 在 `/userdata/developer/audio-agent/runtime/qwen-code-0.27.2/`。当前设备已有这些运行组件；**新设备从零安装尚未做完整实机验收**。不要把其他机器人型号视为已验证环境。

## 1. 在电脑上准备可追溯的源码

从干净的 Git 提交发布。先运行 [离线构建与回放](../development.md#无机器人开发环境)；`git status --short` 应为空。音频、视觉和 Dashboard 是独立服务；`sync-edge.ps1` 只负责 Agent。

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
```

解包不会删除旧文件。升级前应保留运行配置和已知可回退版本；若配置格式变化，按各服务配置文件复核。本文的 `ROBOT_IP` 是占位符，不写死实验室地址。

## 2. 首次准备 Python 环境和凭据

以下命令在机器人上运行。厂家 Python/ROS 包依赖系统环境，实际路径以设备为准：

```sh
mkdir -p /userdata/developer/audio-agent/config /userdata/developer/audio-agent/data /userdata/developer/audio-agent/logs /userdata/developer/audio-agent/releases /userdata/developer/audio-agent/run/uploads /userdata/developer/audio-agent/runtime /userdata/developer/audio-agent/scripts
chmod 700 /userdata/developer/audio-agent/config /userdata/developer/audio-agent/data /userdata/developer/audio-agent/run
python3 -m venv /userdata/audio_service/.venv
LD_LIBRARY_PATH=/middleware/pub/lib /userdata/audio_service/.venv/bin/pip install -r /userdata/audio_service/config/requirements.txt
python3 -m venv --system-site-packages /userdata/vision_service/.venv
/userdata/vision_service/.venv/bin/pip install -r /userdata/vision_service/config/requirements.txt
python3 -m venv --system-site-packages /userdata/developer/dashboard/.venv
/userdata/developer/dashboard/.venv/bin/pip install -r /userdata/developer/dashboard/config/requirements.txt
```

从 [Node.js 官方发行包](https://nodejs.org/en/download)取得与机器人架构兼容的 Node.js 22.22.2，核对官方校验值后放到上述 `runtime/node/` 路径，并确认 `/userdata/developer/audio-agent/runtime/node/bin/node --version`。在该 Node 环境中安装本项目固定的 [Qwen Code](https://github.com/QwenLM/qwen-code/blob/main/docs/users/quickstart.md) 版本：

```sh
base=/userdata/developer/audio-agent
PATH="$base/runtime/node/bin:$PATH" npm install --prefix "$base/runtime/qwen-code-0.27.2" --no-audit --no-fund @qwen-code/qwen-code@0.27.2
test -f "$base/runtime/qwen-code-0.27.2/node_modules/@qwen-code/qwen-code/cli-entry.js"
```

将音频服务的 `DASHSCOPE_API_KEY` 写入 `/userdata/audio_service/config/runtime.env`，将 Agent 的 `QWEN_AUDIO_REALTIME_API_KEY` 写入 `/userdata/developer/audio-agent/config/edge-credentials.env`；若后台使用独立凭据，还需在后者设置 `QWEN_AUDIO_AGENT_BACKEND_API_KEY`。文件格式为每行 `NAME=value`。凭据只保存在机器人上，设置后运行：

```sh
chmod 600 /userdata/audio_service/config/runtime.env /userdata/developer/audio-agent/config/edge-credentials.env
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

三个服务分别使用本机端口 `8091`、`8092`、`8080`。失败时查看对应服务的 `logs/`，不要用 Agent 在线状态代替这些健康检查。

## 4. 发布 Agent

在电脑的仓库根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP
powershell -NoProfile -ExecutionPolicy Bypass -File deploy/audio-agent-edge/sync-edge.ps1 -Deploy -Robot root@ROBOT_IP
```

发布脚本会先离线校验并回放，随后上传新包与 `qwen-bare.sh`、核验哈希、安装依赖、切换发布版本；首次安装无需预设旧版本，升级激活失败时恢复上一版本。机器人端管理命令：

```sh
bash /userdata/developer/audio-agent/scripts/edge-service.sh status
bash /userdata/developer/audio-agent/scripts/edge-service.sh stop
bash /userdata/developer/audio-agent/scripts/edge-service.sh start
```

电脑远程查看 Dashboard：`ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 root@ROBOT_IP`，然后打开 `http://127.0.0.1:8080`。端口转发只影响查看，不替代服务状态检查。

### 核对版本与回退

在开发电脑上用 `git rev-parse HEAD` 记录本次源码提交。`sync-edge.ps1 -CheckRemote -Robot root@ROBOT_IP` 只核对 Agent：它比较本地发布内容哈希、源码提交和工作区是否干净，不代表三个 Python 服务已经同步。机器人上的 Agent 发布包保存在 `/userdata/developer/audio-agent/releases/`；活动版本名写在 `run/active-release`，对应的 `release-manifest.json` 记录源码提交和逐文件哈希。在机器人上查看：

```sh
base=/userdata/developer/audio-agent
active=$(cat "$base/run/active-release")
printf 'active release: %s\n' "$active"
grep -E '"(sourceCommit|sourceDirty|sourceTreeSha256)"' "$base/releases/$active/release-manifest.json"
ls -1 "$base/releases"
```

Agent 激活失败时脚本会恢复原活动版本。需要手动回退且旧版本目录仍在时，在机器人上执行 `bash /userdata/developer/audio-agent/scripts/activate-release.sh <旧发布名>`；该脚本会校验旧包、切换活动版本并检查服务启动。音频、视觉和 Dashboard 目前解压到固定目录，没有自动发布号或自动回退；应在部署记录中注明各服务所用的 Git 提交，升级前保存旧文件和运行配置，回退时恢复旧包并分别重启、检查对应服务。不要用 Agent 的活动版本代替全系统版本。

## 5. 实机验收范围

在前左、正前、前右分别记录本轮呼叫、厂家 polar、FullPlan 反馈、车轮速度和物理停止距离。配置目标为 0.50 米；未经实机证据，不将离线回放写成 V2 成功。目标丢失时必须独立停止。[当前现场 TODO](../../FIELD_TODO.md)
