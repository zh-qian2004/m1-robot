#!/usr/bin/env bash
set -euo pipefail

base=/userdata/developer/audio-agent
release="$base/releases/candidate-20261112"
export PATH="$base/runtime/node/bin:$base/runtime/qwen-code-0.27.2/node_modules/.bin:$PATH"
export TMPDIR="$base/run/tmp"
export XDG_CONFIG_HOME="$base/config"
export QWAUDIO_CONFIG_DIR="$base/config"
export QWAUDIO_DATA_DIR="$base/data"
export QWAUDIO_STATE_DIR="$base/run"
export QWAUDIO_CACHE_DIR="$base/data/cache"
export QWAUDIO_WORKSPACE="$base/data/workspace"
export QWEN_AUDIO_FRONTEND_PROFILE="$release/examples/m1-robot/profile/frontend-profile.json"
export QWEN_CODE_BIN="$base/scripts/qwen-bare.sh"
export QWEN_AUDIO_AGENT_BACKEND_MODEL=qwen3.8-flash
export OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export OPENAI_MODEL=qwen3.8-flash
export QWEN_AUDIO_BACKEND_MCP_SERVERS='[{"name":"m1-robot","type":"stdio","command":"/userdata/developer/audio-agent/runtime/node/bin/node","args":["/userdata/developer/audio-agent/releases/candidate-20261112/examples/m1-robot/backend-mcp.mjs"],"env":[{"name":"M1_DASHBOARD_URL","value":"http://127.0.0.1:8080"}]}]'

set -a
# shellcheck disable=SC1091
source <(tr -d '\r' < "$base/config/edge-credentials.env")
set +a
export OPENAI_API_KEY="${QWEN_AUDIO_AGENT_BACKEND_API_KEY:-$QWEN_AUDIO_REALTIME_API_KEY}"

cd "$release"
exec timeout --signal=TERM --kill-after=5s 60s \
  node cli/bin/qwenaudio.mjs gateway --url http://127.0.0.1:18889 --backend qwen
