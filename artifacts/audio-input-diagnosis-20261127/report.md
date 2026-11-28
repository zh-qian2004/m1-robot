# Audio input service diagnosis — 2026-11-27

Target: `root@192.168.137.169` (`buildroot`)

The initial diagnosis was read-only. Later the user explicitly retired the old
manual-start constraint and authorized the Agent to control audio capture. The
Agent did not move the robot.

## Finding

The Dashboard dependency at `127.0.0.1:8093` is offline because the isolated
`audio_input_service` process was killed by the Linux OOM killer and no
long-running supervisor restarted it.

Evidence:

- At `2026-11-27T16:44:10+08:00`, no process listened on TCP port 8093.
- `/userdata/audio_service/data/audio_input_service.pid` still contained stale PID `13896`.
- The input log records PID 13896 starting successfully at `2026-11-15 18:30:26`
  and listening on `127.0.0.1:8093`.
- Kernel log at monotonic time `493138.930464` records
  `Out of memory: Killed process 13896 (python)` with about 196 MiB anonymous RSS
  and about 21 MiB shared-memory RSS.
- The audit found several other OOM kills in the same boot, no swap, and at the
  check time only 382 MiB reported as available memory. This indicates system-wide
  memory pressure; it does not by itself prove an input-service memory leak.
- Neither a developer-service supervisor nor an audio-agent supervisor process was
  running. The startup log shows service launch at boot but no persistent restart loop.

## Recovery boundary

Starting this service begins live microphone capture into its bounded ring buffer,
so recovery is intentionally not automatic. The现场操作者 must run the interactive
wrapper `audio_service/scripts/manage-input-service.py --start`, read its impact and
stop instructions, and explicitly type `START`. The wrapper verifies health after
startup; `--stop` validates the PID command line before stopping the service.

After recovery, the Agent can read-only recheck `/api/speakers/status` and
`/api/approach/calibration/sample`, then prepare the independent event-timeline
verification. A successful restart is not yet AP-P0-2 acceptance evidence.

## Recovery attempt update

The Agent started `audio_input_service` as PID 12921. Port 8093 became healthy,
microphone input was online with no reported drops, and the Dashboard changed
`speech_capture_timing.available` from `false` to `true`. Available memory fell
from about 382 MiB to about 154 MiB, after which the kernel OOM killer terminated
multiple processes, including Dashboard PID 17165. The input service was stopped
and remains offline pending a lower-memory or isolated deployment design.

Dashboard startup then took about 20 seconds under load, exceeding its hard-coded
15-second health window. `dashboard/scripts/run.sh` was changed to a configurable
60-second default, the remote original was backed up as
`run.sh.before-startup-timeout-20261127`, and Dashboard recovered as PID 19628.

## Lightweight recovery

A resource-safe `timing_only` mode was implemented and deployed. It keeps the
VAD turn-boundary and capture-sequence timeline but does not load the CAM++
speaker embedding model. The input process recovered as PID 31818 with roughly
103 MiB RSS, while the Dashboard remained healthy and available memory was about
474 MiB at verification time. Speaker identity inference is deliberately
unavailable in this mode.

The gateway also now detects when a ROS startup backlog would advance its sample
clock more than 100 ms into the future. It re-anchors at the current packet's
arrival time and marks a discontinuity rather than silently publishing impossible
future timestamps. After deployment, recent Dashboard events reported
`audio_timing_available=true` instead of
`capture_metadata_expired_or_missing`.
