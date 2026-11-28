#!/usr/bin/env bash
# Stop only the localization process belonging to this project.
set -eo pipefail
ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PID_FILE="$ROOT/data/audio_localization_service.pid"
ENTRY="$ROOT/src/localization_main.py"

if [[ ! -f "$PID_FILE" ]]; then
  echo "sound_localization is not running (no PID file)"
  exit 0
fi
PID=$(cat "$PID_FILE" 2>/dev/null || true)
if [[ ! "$PID" =~ ^[1-9][0-9]*$ ]]; then
  echo "sound_localization PID file is invalid; refusing to stop any process" >&2
  exit 1
fi
if ! kill -0 "$PID" 2>/dev/null; then
  rm -f "$PID_FILE"
  echo "sound_localization stale PID file removed"
  exit 0
fi
if ! tr '\0' '\n' < "/proc/$PID/cmdline" | grep -Fxq -- "$ENTRY"; then
  echo "PID $PID does not belong to sound_localization; refusing to stop it" >&2
  exit 1
fi
kill "$PID" 2>/dev/null || true
for _ in $(seq 1 100); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f "$PID_FILE"
    echo "sound_localization stopped (PID $PID)"
    exit 0
  fi
  sleep 0.1
done
# Recheck ownership before escalation in case a PID was recycled.
if tr '\0' '\n' < "/proc/$PID/cmdline" | grep -Fxq -- "$ENTRY"; then
  kill -9 "$PID" 2>/dev/null || true
fi
rm -f "$PID_FILE"
