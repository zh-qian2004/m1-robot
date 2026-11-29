# Approach runtime audit

- UTC: 20261129T133149Z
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
| sound | base_link | base_link | unknown | 348.986 | unknown | unknown |
| vision | unknown | detector_pixels | -1 | unknown | 204.515 | unknown |
| head | unknown | unknown | 1 | unknown | 139.797 | False |
| scan | laser_frame | laser_frame | -1 | 263.741 | 52.176 | True |
| vehicle | unknown | unknown | unknown | unknown | 153.49 | False |

Signs are configuration values, not new physical calibration. A valid publisher timestamp does not prove acquisition latency is calibrated.
See `input-state.json` for availability, source timing, person count, and per-input errors. Missing data remains unknown.
