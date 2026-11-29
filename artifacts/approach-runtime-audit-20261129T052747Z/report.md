# Approach runtime audit

- UTC: 20261129T052747Z
- Robot: `192.168.137.169` / `buildroot`
- Three health rounds all reachable: `true`
- Health states consistent across rounds: `true`
- All services report ready/healthy: `true`
- File comparison: `{"same": 7, "different": 2, "local_only": 0, "robot_only": 0, "missing_both": 0}`
- Safety: read-only inspection only; no recording, calibration, head, or base action was initiated.

The three files changed for this deployment (`approach_perception.py`, `approach_person.py`, and
`dashboard.json`) are all `same`. The two differences are pre-existing Audio Service localization source
files and are outside this deployment.

See `services.json`, `file-hashes.json`, and `robot-state.json` for evidence. A `different` hash does not infer which side is newer.
