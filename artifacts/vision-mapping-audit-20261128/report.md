# Vision sequence-domain and capture-latency audit

- Time: 2026-11-28 15:31–17:02 Asia/Shanghai
- Scope: read-only inspection, controlled service restarts, local tests and deployment; no motion, head action or audio recording.

## Corrected conclusion

The previously reported 3.5-second visual delay was false. The detector JSON `frame_seq` and the camera Header `seq` are different counters that happened to differ by about 34–35 at the time of the first audit. Matching them by numeric equality paired unrelated frames.

Disassembly and the vendor `/userdata/log/vision/img_sub.log` establish the real contract:

- `ImgSubscription::onNv12` maintains an internal image-callback counter.
- `parseNotifySeq` parses the camera Header `seq` as `notify_seq`.
- `getNv12Latest` and detector JSON expose the internal callback counter as `frame_seq`.
- The vendor log periodically emits exact pairs such as `#8700 notify_seq=756849`.

After binding only those logged pairs, two live exact-anchor measurements were:

| Detector internal sequence | Camera notify sequence | Capture to Header receipt | Header receipt to detector result | Capture to result |
| ---: | ---: | ---: | ---: | ---: |
| 8700 | 756849 | 65.009 ms | 96.242 ms | 161.251 ms |
| 10300 | 758490 | 60.526 ms | 123.025 ms | 183.551 ms |

The camera and detector pipeline is therefore currently about 0.16–0.18 seconds at proven anchors, not 3.5 seconds.

## Secondary finding: stale replay after reconnect

The reliable detector-result subscription replayed queued old results whenever Vision Service reconnected. Because replay and production ran at similar rates, the consumer remained behind. The result subscription now uses sensor-data/best-effort QoS so reconnects begin from current state. A controlled vendor plugin restart and detector endpoint stop/start confirmed the result sequence again tracks the current image-subscription sequence to within about one frame.

## Safety changes

- `vision_service` parses exact internal-sequence/camera-sequence anchors from the vendor log.
- Numeric equality alone is rejected; frames without a proven mapping receive no capture time.
- Every 100th frame may wait up to 0.5 seconds for the asynchronously flushed log anchor.
- Runtime diagnostics expose anchor count, latest anchor, last successful binding and latency distributions.
- Dashboard preserves only `vendor_img_sub_log_exact_anchor` bindings and otherwise clears unproven capture timestamps.
- Detector results use best-effort latest-state QoS to prevent stale replay after reconnect.

## Remaining limitation

The vendor log emits exact mappings only every 100 frames. Exact capture time is therefore available for sparse anchors, not every result. Interpolating between anchors would require an explicit bounded-error contract that detects restarts, skipped callbacks, counter-offset changes and stale anchors. Until such a contract is implemented and tested, non-anchor frames remain fail-closed for capture-time-dependent fusion.

## Verification

- Vision Service tests: 34 passed.
- Dashboard tests: 316 passed, 7 skipped.
- Deployed Vision Service and Dashboard both report healthy after restart.
- A bounded exact-anchor latency distribution is now exposed by `/api/health`. After the statistics deployment, 25 fresh exact samples measured 167.8–240.6 ms capture-to-result (median 184.1 ms) and 94.4–177.0 ms Header-to-result (median 123.4 ms). This is development evidence, not yet a frozen independent latency bound.
- No robot motion or new audio recording was performed.

## Artifacts and rollback

- Vendor plugin snapshot: `libvision_server_plugin.so` in this directory.
- Camera process snapshot: `media_video` in this directory.
- Detector preprocessing audit: `geometry-contract.md`; it proves full-frame `640x640` to `960x544` resize but leaves the square-source to `2560x1440` CameraInfo mapping unverified.
- Pre-deploy robot backup: `robot-before-vision-binding/`.
- Remote Vision Service backup: `/userdata/vision_service/backups/20261128-camera-header-binding/`.
- Pre-statistics runtime backup: `/userdata/vision_service/backups/20261128-latency-stats/ros_runtime.py.before`.
- Remote Dashboard backup: `/userdata/developer/dashboard/src/approach_perception.py.before-vendor-sequence-domain-fix-20261128`.
