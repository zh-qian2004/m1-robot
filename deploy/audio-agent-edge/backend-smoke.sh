#!/usr/bin/env bash
set -euo pipefail

base=/userdata/developer/audio-agent
export PATH="$base/runtime/node/bin:$base/runtime/qwen-code-0.27.2/node_modules/.bin:$PATH"
export TMPDIR="$base/run/tmp"
export XDG_CONFIG_HOME="$base/config"

set -a
if [[ ${EDGE_BACKEND_KEY_SOURCE:-backend} == realtime ]]; then
  # shellcheck disable=SC1091
  source <(tr -d '\r' < "$base/config/edge-credentials.env")
  export OPENAI_API_KEY="${QWEN_AUDIO_AGENT_BACKEND_API_KEY:-$QWEN_AUDIO_REALTIME_API_KEY}"
else
  # shellcheck disable=SC1091
  source <(tr -d '\r' < "$base/config/backend-credentials.env")
  export OPENAI_API_KEY="$DASHSCOPE_API_KEY"
fi
set +a
export OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export OPENAI_MODEL=qwen3.8-flash

cd "$base/data/workspace"
exec timeout --signal=TERM --kill-after=5s 70s qwen \
  --bare --auth-type openai --model "$OPENAI_MODEL" \
  --max-tool-calls 0 --max-wall-time 45s --output-format json \
  --prompt '只回复 EDGE_BACKEND_OK，不调用工具。'
