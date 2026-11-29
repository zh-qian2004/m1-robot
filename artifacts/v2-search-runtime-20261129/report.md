# Approach runtime audit

本报告的五路表为初版顺序SSH采集：sound/vision年龄包含两次SSH握手与请求间隔，不能解释为传感器或传输延迟。
后续脚本改为机器人内一次SSH顺序获取三路数据；新鲜度以[最终报告](../v2-search-runtime-final-20261129/report.md)为准。
本报告三轮健康状态与文件哈希检查仍有效。

- UTC: 20261129T130426Z
- Robot: `192.168.137.169` / `buildroot`
- Three health rounds all reachable: `true`
- Health states consistent across rounds: `true`
- All services report ready/healthy: `true`
- File comparison: `{"same": 14, "different": 1, "local_only": 0, "robot_only": 0, "missing_both": 0}`
- Safety: read-only inspection only; no recording, calibration, head, or base action was initiated.

See `services.json`, `file-hashes.json`, and `robot-state.json` for evidence. A `different` hash does not infer which side is newer.

## Input freshness and coordinates

Sequential snapshots on the robot monotonic clock; ages are milliseconds. Capture estimates and receipt times are distinct.

| Input | Observed frame | Configured frame | Configured bearing sign | Capture age | Receipt age | timestamp_valid |
|---|---|---|---:|---:|---:|---|
| sound | base_link | base_link | unknown | 7720.981 | unknown | unknown |
| vision | unknown | detector_pixels | -1 | unknown | 3960.397 | unknown |
| head | unknown | unknown | 1 | unknown | 64.541 | False |
| scan | laser_frame | laser_frame | -1 | 401.186 | 119.753 | True |
| vehicle | unknown | unknown | unknown | unknown | 77.237 | False |

Signs are configuration values, not new physical calibration. A valid publisher timestamp does not prove acquisition latency is calibrated.
See `input-state.json` for availability, source timing, person count, and per-input errors. Missing data remains unknown.
