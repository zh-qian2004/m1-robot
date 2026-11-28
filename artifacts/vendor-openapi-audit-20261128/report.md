# Joyin OpenAPI v0.3 audit for caller approach

- Audit time: 2026-11-28 18:01 Asia/Shanghai
- Source: `OpenAPI 接口文档 v0.3(1).docx`
- Source SHA-256: `C10D5BC8F539812C5AE151A2C3CE9EF80406753E84EE18566F5A77D63C01DD22`
- Project target: a user calls the robot once, and the robot safely approaches the correct caller.

## Applicable interfaces

- Cloud OpenAPI base URLs are `https://api-open-test.joyin-ai.com` and `https://api-open.joyin-ai.com`.
- Device requests require `X-Access-Key`, timestamp, nonce, signature, device serial number, device type (`2` for M-1), and API/signature version headers. These are cloud APIs, not endpoints served directly by `192.168.137.169`.
- Native follow lifecycle is exposed as `/api/v1/open/follow/{start,pause,resume,stop,status}`. A successful start response only proves command acceptance; follow establishment must be verified from status and physical evidence.
- The `ID` field on follow start is explicitly documented as an unused placeholder. It therefore cannot bind a selected visual track or prove that the robot follows the caller.
- Basic motion supports `move`, `stop`, `strafe`, and `emergency_stop`; wheel-base operation uses `mode=on_car`. These endpoints remain inappropriate for target association and are not enabled by this audit.
- Map navigation accepts map pixel points and reports a lifecycle status. It is useful only after a map, device pose, pixel-to-metric contract, and local safety/stop evidence exist.
- System status events expose Wi-Fi connection state and the device IP, but callback configuration requires vendor coordination.

## Engineering decision

The OpenAPI document strengthens the existing architecture rather than replacing it:

1. Local audio, vision, and LiDAR evidence must first associate the current call to one person and produce a safe target.
2. Vendor follow may later be evaluated as an execution backend, but its ignored `ID` means it cannot be trusted to follow the selected caller without an independent target-lock test.
3. HTTP success or `data.code=0` is never treated as physical completion. Status, wheel feedback, displacement, stop distance, cancellation, and emergency stop must be observed independently.
4. The current static calibration remains motion-free and does not require cloud credentials.

## Wireless verification

- Robot SSH at `192.168.137.169:22` is reachable through Windows interface `本地连接* 2`, a `Microsoft Wi-Fi Direct Virtual Adapter #2` route for `192.168.137.0/24`.
- No USB network adapter is required by the current route.
- The robot reported mounted on the wheel base, not charging, controller idle, and both wheel speeds zero.
- LiDAR stopped publishing after the physical state change and was restored with the vendor `/lidar_enable` Trigger service. Fresh scans then contained about 444–445 valid points. The reversal is `/lidar_disable`.

## New reusable collection plan

`dashboard/scripts/collect-approach-calibration.py --plan static-six-phone` records exactly six static segments: three development positions and three independent holdout positions. It omits background and visible-motion segments, saves sensor/track metadata and one context JPEG per segment, retains no PCM, and sends no base or head actions.

## Control-plane incident before collection

- After LiDAR recovery, a malformed `/BusinessAppRpt_topic` payload exposed an unguarded nested `.get()` in `approach_ros.py`; the local fix rejects non-object payloads and clears transient ROS errors after a successful spin. The relevant local test set passed 43 tests.
- Deployment could not complete because the robot SSH service stopped returning a protocol banner. Port `12321` likewise accepted TCP but did not return HTTP. Windows had no remaining robot SSH process or TCP session, so the hang was on the robot control plane rather than the wireless route.
- No undocumented control request or whole-robot remote reboot was attempted. The next safe recovery is a physical power restart, followed by read-only wheel/sensor checks, deployment, LiDAR enable, and only then static collection.

Recovery completed at 18:30 Asia/Shanghai: hardware reboot restored SSH and all three project services. The parsing fix was deployed with matching local/remote SHA-256 `1ca66206f1345dbb217c0cc519feb4054a4865a467fcfd15588a44f26c9bd490`; Dashboard restarted as PID 6709 and reports no Approach ROS error. The robot then reported that it was still on the charger (`is_on_car=0`, `is_on_charger=2`, `is_charging=true`), so motion and calibration remain blocked until it is physically removed and mounted on the wheel base.

At 18:37 the robot reported `is_on_car=1`, `is_on_charger=0`, `is_charging=false`, idle controller, and zero wheel speeds. `/lidar_enable` eventually returned `success=True` after a slow initialization; scan sequence continued increasing after the client exited, with about 439–442 valid points and sub-second age. Static six-point collection is therefore ready, while all motion remains blocked by the missing profile and later acceptance gates.
