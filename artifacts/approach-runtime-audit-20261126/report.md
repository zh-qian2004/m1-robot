# Approach runtime audit

- UTC: 20261126T131513Z
- Robot: `192.168.137.169` / `buildroot`
- Three health rounds all reachable: `true`
- Payloads byte-equivalent across rounds: `false` (dynamic ages/PIDs may legitimately differ)
- File comparison: `{"same": 5, "different": 3, "local_only": 0, "robot_only": 0, "missing_both": 1}`
- Safety: read-only inspection only; no recording, calibration, head, or base action was initiated.

See `services.json`, `file-hashes.json`, and `robot-state.json` for evidence. A `different` hash does not infer which side is newer.
