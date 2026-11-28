# Static call event and LiDAR recovery report

- Time: 2026-11-28 15:10–15:47 Asia/Shanghai
- Robot: `192.168.137.169`
- Purpose: build a read-only call-to-target audit event and restore spatial observation without commanding head or base motion.

## Implemented and verified

- Added stable `call_event_id` generation from trusted session/turn and audio capture identity.
- Added read-only `POST /api/approach/resolve`; it never starts a native session and always reports `movement_requested=false` and `movement_started=false`.
- Added unit/API tests. Relevant suite result before the final local-only history change: `79 passed, 1 skipped` (the skip is an unavailable optional dependency).
- Deployed `approach_perception.py` and `main.py` to the robot. Remote backups:
  - `/userdata/developer/dashboard/src/approach_perception.py.before-call-event-20261128`
  - `/userdata/developer/dashboard/src/main.py.before-call-event-20261128`
- Negative robot smoke produced `status=needs_target`, `reason=perception_profile_invalid`, and no movement request/start.

## LiDAR diagnosis and recovery

- Initial condition: `/HardwareLidar_topic` had one publisher but no messages during a direct five-second subscription; Dashboard's cached scan was about 19 hours old.
- Called the vendor `/lidar_enable` Trigger service. Result: success, followed by 49 `LaserScan` messages in eight seconds; frames contained about 430 valid ranges.
- Dashboard subsequently reported fresh scan timestamps. The failure was a disabled sensor, not a missing publisher or Dashboard-only cache fault.
- Stop/reversal method: call `/lidar_disable`. It was not called because fresh LiDAR is required for continuing diagnostics.
- No base/head/audio-recording action was sent.

## Deployment interruption

The final local changes (`approach_ros.py` configurable 300-header history and the matching Dashboard configuration) passed tests but were not deployed: the USB Ethernet interface disappeared from Windows during the deployment attempt. The robot remained off the wheeled base and charging at the last successful observation.
