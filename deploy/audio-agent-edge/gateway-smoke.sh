#!/usr/bin/env bash
set -euo pipefail

base=/userdata/developer/audio-agent
release="$base/releases/candidate-20261112"
export PATH="$base/runtime/node/bin:$PATH"
export QWAUDIO_CONFIG_DIR="$base/config"
export QWAUDIO_DATA_DIR="$base/data"
export QWAUDIO_STATE_DIR="$base/run"
export QWAUDIO_CACHE_DIR="$base/data/cache"
export QWEN_AUDIO_FRONTEND_PROFILE="$release/examples/m1-robot/profile/frontend-profile.json"

set -a
# shellcheck disable=SC1091
source <(tr -d '\r' < "$base/config/edge-credentials.env")
set +a

cd "$release"
exec timeout --signal=TERM --kill-after=5s 45s \
  node cli/bin/qwenaudio.mjs gateway --url http://127.0.0.1:18889 --backend none
