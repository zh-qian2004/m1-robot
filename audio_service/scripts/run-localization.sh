#!/usr/bin/env bash
# Independent shared-PCM localization worker. No ROS or API credentials required.
set -eo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PID_FILE="$ROOT/data/audio_localization_service.pid"
CONFIG="${AUDIO_LOCALIZATION_CONFIG:-$ROOT/config/localization.json}"
PY="$ROOT/.venv/bin/python"
ENTRY="$ROOT/src/localization_main.py"
PORT=8095
CONSOLE_LOG="$ROOT/logs/localization_console.log"

if [[ "${AUDIO_LOCALIZATION_DISABLED:-0}" == 1 || -f "$ROOT/data/localization.disabled" || ! -f "$CONFIG" ]]; then
  echo "sound_localization disabled or configuration absent; skipped"
  exit 0
fi

if [[ -f "$PID_FILE" ]]; then
  OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
  if [[ "$OLD_PID" =~ ^[1-9][0-9]*$ ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    if tr '\0' '\n' < "/proc/$OLD_PID/cmdline" | grep -Fxq -- "$ENTRY"; then
      echo "sound_localization already running (PID $OLD_PID)"
      exit 0
    fi
    echo "PID file belongs to another process; refusing to overwrite $PID_FILE" >&2
    exit 1
  fi
  rm -f "$PID_FILE"
fi

export LD_LIBRARY_PATH="/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty:${LD_LIBRARY_PATH:-}"
export PYTHONUNBUFFERED=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
export AUDIO_LOCALIZATION_CONFIG="$CONFIG"
export ALSA_CONFIG_PATH="$ROOT/config/alsa-localization.conf"

if [[ ! -f "$ALSA_CONFIG_PATH" ]]; then
  echo "sound_localization requires shared capture configuration $ALSA_CONFIG_PATH" >&2
  exit 1
fi

if [[ ! -x "$PY" || ! -f "$ENTRY" ]]; then
  echo "sound_localization requires $PY and $ENTRY" >&2
  exit 1
fi
if ! "$PY" -c 'import numpy, fastapi, uvicorn, ctypes, ctypes.util; ctypes.CDLL(ctypes.util.find_library("asound") or "libasound.so.2")'; then
  echo "sound_localization requires NumPy, FastAPI, uvicorn and libasound in the existing environment" >&2
  exit 1
fi
if "$PY" -c "import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1',$PORT))==0 else 1)"; then
  echo "127.0.0.1:$PORT is already occupied; refusing to start another worker" >&2
  exit 1
fi

mkdir -p "$ROOT/data" "$ROOT/logs"
if [[ -f "$CONSOLE_LOG" ]]; then
  SIZE=$(stat -c %s "$CONSOLE_LOG" 2>/dev/null || echo 0)
  if [[ "$SIZE" -gt 5242880 ]]; then mv -f "$CONSOLE_LOG" "$CONSOLE_LOG.1"; fi
fi
# The six-channel reader has a 64 ms deadline and must win short CPU bursts
# against dashboard/vision workloads. A modest negative niceness is enough;
# real-time scheduling would risk starving vendor control processes.
nohup nice -n -10 "$PY" "$ENTRY" </dev/null >>"$CONSOLE_LOG" 2>&1 &
PID=$!
echo "$PID" > "$PID_FILE"

worker_ready() {
  if command -v busybox >/dev/null 2>&1; then
    busybox wget -q -T 1 -O - "http://127.0.0.1:$PORT/api/health" 2>/dev/null
  else
    curl -fsS --max-time 1 "http://127.0.0.1:$PORT/api/health" 2>/dev/null
  fi | grep -Eq '"service"[[:space:]]*:[[:space:]]*"sound_localization"'
}

for _ in $(seq 1 150); do
  if ! kill -0 "$PID" 2>/dev/null; then
    echo "sound_localization exited during startup:" >&2
    tail -n 20 "$CONSOLE_LOG" >&2 || true
    rm -f "$PID_FILE"
    exit 1
  fi
  # The API remains useful while capture is degraded, including error diagnosis.
  if worker_ready; then
    echo "sound_localization started (PID $PID), http://127.0.0.1:$PORT"
    exit 0
  fi
  sleep 0.1
done
echo "sound_localization health check failed; stopping its managed process" >&2
bash "$ROOT/scripts/stop-localization.sh"
exit 1
