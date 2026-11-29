# Approach runtime audit

- UTC: 20261129T143120Z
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
| sound | base_link | base_link | unknown | 188.334 | unknown | unknown |
| vision | unknown | detector_pixels | -1 | unknown | 114.39 | unknown |
| head | unknown | unknown | 1 | unknown | 120.227 | False |
| scan | laser_frame | laser_frame | -1 | 373.632 | 166.203 | True |
| vehicle | unknown | unknown | unknown | unknown | 136.835 | False |

Signs are configuration values, not new physical calibration. A valid publisher timestamp does not prove acquisition latency is calibrated.
See `input-state.json` for availability, source timing, person count, and per-input errors. Missing data remains unknown.

## Recovery outcome

- User confirmed the earlier robot power-off / possible depleted battery. SSH recovered at 22:29 CST after power was restored.
- Local Dashboard forwarding to `http://127.0.0.1:8080` was re-established and verified accessible.
- All three health rounds passed. The 14 matching files include the deployed post-stop head-pose fix; the sole difference remains the previously retained production localization DSP.
- Manufacturer parameter readback confirmed follow distance and StopHold `0.3 m`, head-buffer stop disabled, and HeadOnly/FullPlan startup pitch `25`. Raw receipt: `vendor-parameters.json`.
- Current state is charging, `is_on_car=0`, `is_on_charger=2`; controller idle, native session inactive, both wheel speeds zero.
- No head/base action or recording was performed during recovery. Person geometry and real approach verification remain pending until the robot is off the charger and mounted again.
