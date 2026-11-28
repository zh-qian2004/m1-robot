# Motion-disabled approach profile deployment

- Time: 2026-11-28 20:15–20:55 Asia/Shanghai
- Target: user calls the robot and the robot safely approaches the correct user.
- Binary result: **problem remains**; there is no independent end-to-end success record.

## Completed

- Built `dashboard/data/approach-calibration.json` deterministically from the verified horizontal-bearing component and the two-stage person/LiDAR range analysis.
- Added `empirical_horizontal_bearing_lidar_2d` runtime support and a reusable profile builder.
- Relevant local tests: 46 passed, 1 skipped.
- Deployed `person_fusion.py`, `approach_perception.py`, and the candidate profile to the robot; SHA-256 values matched the local files.
- The robot loaded profile `static-approach-candidate:91e9472ae8ef2042261d0ce3` with `profile_error=null`.
- Preflight remained fail-closed with these blockers: vision capture timing, LiDAR capture timing, sound upstream latency, utterance upstream latency, native target mapping, and native target capture timing.
- Before the later network loss, ROS was online, LiDAR was fresh, the controller was `idle`, the robot was on the wheel base and not charging, and both wheel speeds were 0.

The candidate file explicitly records `deployable=false` and `motion_allowed=false`. No head or base command was sent.

## Deployment incident and recovery

The first manual Dashboard restart omitted the vendor/ROS environment and failed once on `libssl.so.3`; a second partial start lacked `rclpy`. The service was then restarted with the repository's existing `scripts/run.sh`, which restored the full ROS environment. Final restored Dashboard PID was `22826`, ROS reported online, and live sensor data returned. Two long-running diagnostic grep processes created by the audit were terminated.

Rollback copies are on the robot at `/userdata/developer/dashboard/backups/20261128T2015-candidate/`.

## Audio timing development evidence

Reusable tools:

- `audio_service/scripts/collect-audio-pipeline-timing.py`
- `audio_service/scripts/analyze-audio-pipeline-timing.py`

Short diagnostic PCM was saved under `artifacts/audio-pipeline-timing-*`. Environment-only audio did not meet the correlation gate. Paced self-speaker chirp trials produced consistent multi-channel peaks and no processed-stream drops, with preliminary processed-minus-raw offsets near 0.80–0.81 seconds. These are development measurements only: the analyzer deliberately outputs `timing_verified=false` until a timestamped independent/holdout set establishes a conservative bound.

During the next timestamped trial, `192.168.137.169` became unreachable by ping and SSH. The Windows `192.168.137.1/24` Wi-Fi Direct interface and route remained present, so the current physical blocker is restoring the robot's wireless connection. No motion command was sent before the loss.
