# Audio input timing-only deployment — 2026-11-27

## Outcome

- `audio_input_service` is running on robot port 8093 as PID 31818.
- Mode is `timing_only`; capture is ready and input is online.
- The CAM++ speaker embedding model is not loaded.
- Dashboard `/api/approach/calibration/sample` reports
  `speech_capture_timing.available=true`.
- Recent `speaker.turn.started`, `speaker.turn.ended`, and `speaker.identity`
  timeline events reported `audio_timing_available=true` with bounded sequence
  intervals.
- Dashboard remains healthy through the local SSH forward at
  `http://127.0.0.1:8080`.

## Resource observation

At verification time the input process used approximately 103 MiB RSS and the
robot reported approximately 474 MiB available memory. This is materially safer
than the full identity model attempt, which reduced available memory to about
154 MiB and preceded a global OOM cascade. The robot has no swap, so continued
resource monitoring is still required.

A later 10-event Dashboard snapshot contained 7 timing-valid events and 3 events
explicitly rejected as `input_discontinuity`. This is the intended fail-closed
behavior after a timeline re-anchor, but it is only a runtime smoke test—not the
independent AP-P0-2 acceptance dataset.

## Changes and rollback

Deployed files:

- `/userdata/audio_service/src/speaker_identity.py`
- `/userdata/audio_service/src/input_main.py`
- `/userdata/audio_service/src/audio_gateway.py`
- `/userdata/audio_service/scripts/run-input.sh`

Backups:

- `speaker_identity.py.before-timing-only-20261127`
- `input_main.py.before-timing-only-20261127`
- `run-input.sh.before-timing-only-20261127`
- `audio_gateway.py.before-timeline-rebase-20261127`

`run-input.sh` defaults `AUDIO_INPUT_SPEAKER_MODE` to `timing_only`. Full
speaker identity remains available only by explicitly setting the mode to
`identity` after establishing an adequate memory budget.

## Verification

Local targeted suite:

```text
55 passed
```

The suite covers the gateway API/timeline, speaker identity including timing-only
behavior, capture timing index, and input frames. Robot-side Python compilation
and deployed SHA256 checks also passed.
