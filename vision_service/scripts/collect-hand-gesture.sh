#!/usr/bin/env bash
set -eo pipefail

export ROS_DOMAIN_ID=0
export ROS_LOCALHOST_ONLY=1
export ROS_HOME=/userdata/vision_service/data/ros_home
export ROS_LOG_DIR=/userdata/vision_service/logs
export FASTRTPS_DEFAULT_PROFILES_FILE=/app/joyin/config/fastdds_shm.xml
. /middleware/humble/setup.sh
set -u
export AMENT_PREFIX_PATH=/app/joyin:${AMENT_PREFIX_PATH:-}
export PYTHONPATH=/app/joyin/local/lib/python3.10/dist-packages:${PYTHONPATH:-}
export LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty:${LD_LIBRARY_PATH:-}
PYTHON=/userdata/vision_service/.venv/bin/python
if [[ ! -x "$PYTHON" ]]; then
  PYTHON=/userdata/developer/dashboard/.venv/bin/python
fi
exec "$PYTHON" /userdata/vision_service/scripts/collect-hand-gesture.py "$1"
