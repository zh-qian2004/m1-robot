# Approach runtime audit

- UTC: 20261129T115441Z
- Robot: `192.168.137.169` / `buildroot`
- Three health rounds all reachable: `true`
- Health states consistent across rounds: `false`
- All services report ready/healthy: `false`
- File comparison: `{"same": 12, "different": 1, "local_only": 0, "robot_only": 0, "missing_both": 0}`
- Safety: read-only inspection only; no recording, calibration, head, or base action was initiated.

See `services.json`, `file-hashes.json`, and `robot-state.json` for evidence. A `different` hash does not infer which side is newer.

解释：前两轮语音Agent supervisor仍为starting，第三轮已healthy，因此跨轮一致性和全轮就绪为false；全部HTTP请求成功。不同文件仅为有意保留的现网DSP。本报告保存重启过程，不作为最终稳定运行验收。
