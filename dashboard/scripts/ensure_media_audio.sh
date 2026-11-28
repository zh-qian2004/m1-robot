#!/usr/bin/env bash
set -euo pipefail

ROOT=/userdata/developer/dashboard
ALSA_CONFIG=/userdata/audio_service/config/alsa-localization.conf

capture_is_ready() {
  "$ROOT/.venv/bin/python" - <<'PY'
import json
import urllib.request

try:
    with urllib.request.urlopen("http://127.0.0.1:8091/api/health", timeout=0.5) as response:
        status = json.load(response).get("input", {})
except Exception:
    raise SystemExit(1)
age = status.get("last_frame_age_ms")
if status.get("online") is not True or not isinstance(age, (int, float)) or age >= 1000:
    raise SystemExit(1)
PY
}

wait_for_media_audio_ready() {
  for _ in $(seq 1 120); do
    if pgrep -x media_audio >/dev/null 2>&1 && capture_is_ready; then
      return 0
    fi
    sleep 0.25
  done
  echo "media_audio is running but fresh PCM capture did not recover" >&2
  return 1
}

restore_speaker_volume() {
  "$ROOT/.venv/bin/python" - "$ROOT" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root / "src"))
from speaker_volume import SpeakerVolume

config = json.loads((root / "config" / "dashboard.json").read_text(encoding="utf-8"))
volume_config = config.get("speaker_volume", {})
startup_percent = int(volume_config.get("startup_percent", 40))
status = SpeakerVolume(volume_config).set_percent(startup_percent)
if status.get("percent") != startup_percent:
    raise SystemExit(
        f"speaker volume verification failed: expected={startup_percent}, actual={status.get('percent')}"
    )
print(f"speaker volume restored: {startup_percent}% ({status.get('db_gain')} dB)")
PY
}

if pgrep -x media_audio >/dev/null 2>&1; then
  wait_for_media_audio_ready
  restore_speaker_volume
  exit 0
fi

mkdir -p /userdata/joyin/ros_home /userdata/log/media_audio/ros

# Keep recovery launches aligned with audio_service's active isolation config.
MEDIA_DOMAIN_ID=0
if [[ -r /userdata/audio_service/config/service.json && -x /userdata/audio_service/.venv/bin/python ]]; then
  MEDIA_DOMAIN_ID=$(/userdata/audio_service/.venv/bin/python -c '
import json
with open("/userdata/audio_service/config/service.json") as handle:
    config = json.load(handle)
bridge = config.get("media_audio_bridge", {})
print(int(bridge.get("domain_id", 43)) if bridge.get("enabled") else 0)
')
fi

cd /app/joyin/bin
env \
  ROS_VERSION=2 \
  ROS_PYTHON_VERSION=3 \
  ROS_DISTRO=humble \
  ROS_DOMAIN_ID="$MEDIA_DOMAIN_ID" \
  ROS_LOCALHOST_ONLY=1 \
  ROS_HOME=/userdata/joyin/ros_home \
  ROS_LOG_DIR=/userdata/log/media_audio/ros \
  FASTRTPS_DEFAULT_PROFILES_FILE=/app/joyin/config/fastdds_shm.xml \
  ALSA_CONFIG_PATH="$ALSA_CONFIG" \
  LD_LIBRARY_PATH=/opt/ros/humble/lib/aarch64-linux-gnu:/opt/ros/humble/lib:/app/joyin/lib:/app/joyin/lib/thirdparty:/middleware/lib:/middleware/pub/lib:/usr/hobot/lib:/usr/hobot/lib/sensor:/system/lib:/system/usr/lib:/lib \
  taskset -c 4 ./media_audio >/dev/null 2>&1 &

if wait_for_media_audio_ready; then
  # media_audio writes its own DAC default during initialization. Restore the
  # project value only after fresh PCM proves initialization really succeeded.
  restore_speaker_volume
  exit 0
fi

echo "media_audio failed to start" >&2
exit 1
