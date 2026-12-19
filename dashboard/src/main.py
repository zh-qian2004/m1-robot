import asyncio
import copy
import json
import logging
import os
import threading
import time
import urllib.request
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from audio_agent_status import AudioAgentStatus
from audio_monitor import AudioMonitor
from camera_stream import CameraStream
from approach_head_follow import ApproachHeadFollow
from approach_person import ApproachController, ApproachError
from approach_route import audit_geometric_route
from approach_ros import ApproachRosTransport
from interaction_ros import VendorInteractionSessionTransport
from control_audit import ControlAudit
from head_tracking import HeadTrackingController
from head_command import HeadCommand
from head_tracking_ros import HeadTrackingRosTransport
from motion_control import MotionControlError, MotionController
from motion_sequence import MotionSequenceController
from ros_collector import ROSCollector
from speaker_volume import SpeakerVolume, VolumeError
from sound_localization_client import SoundLocalizationClient
from sound_gaze import SoundGazeController
from state import StateStore
from system_monitor import SystemMonitor
from tts_player import AudioServiceClient, TTSRequestError
from vision_client import VisionServiceClient


ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config" / "dashboard.json").read_text(encoding="utf-8"))
if CONFIG.get("battery_history_log") == "auto":
    CONFIG["battery_history_log"] = "/userdata/log/business/business_task_plugin.log"
COMMAND_CONFIG = json.loads((ROOT / "config" / "vendor_commands.json").read_text(encoding="utf-8"))
STORE = StateStore(CONFIG)
AUDIO = AudioMonitor(
    CONFIG.get("audio", {}),
    on_activity=lambda _payload: STORE.note_topic("audio"),
)
ROS = ROSCollector(STORE)
SYSTEM = SystemMonitor(STORE)
AUDIT = ControlAudit(str(ROOT / "logs" / "motion_control.jsonl"))
MOTION = MotionController(
    COMMAND_CONFIG, STORE, AUDIT,
    business_publisher=ROS.publish_business_request,
)
TTS = AudioServiceClient(CONFIG.get("tts", {}))
VOLUME = SpeakerVolume(CONFIG.get("speaker_volume", {}))
VISION = VisionServiceClient(CONFIG.get("vision", {}))
SOUND_LOCALIZATION = SoundLocalizationClient(CONFIG.get("sound_localization_service", {}))
AUDIO_AGENT = AudioAgentStatus(
    CONFIG.get("audio_agent", {}).get("stale_after_seconds", 6)
)
LOG = logging.getLogger("dashboard")


def _head_tracking_observation():
    observation = STORE.motion_observation()
    motion = MOTION.status()
    command = motion.get("command") or {}
    definition = MOTION.commands.get(command.get("command_id"), {})
    observation["command"] = {
        "phase": command.get("phase"),
        "controls_head": bool(definition.get("physical_effect", {}).get("head")),
    }
    observation["emergency"] = bool(motion.get("emergency", {}).get("active"))
    with STORE.lock:
        observation["imu"] = dict(STORE.data.get("imu") or {})
    return observation


BASE_GATE_LOCK = threading.RLock()
HEAD_TRACKING = HeadTrackingController(
    HeadTrackingRosTransport(submission_lock=BASE_GATE_LOCK), _head_tracking_observation,
    STORE.audio_source_localization,
    visual_target=STORE.audio_visual_target,
    search_vision=lambda: _sampling_perception().search_vision(),
    visual_aim=lambda evidence: _perception().visual_aim(evidence),
    head_move=lambda **kwargs: HEAD_COMMAND.move(**kwargs),
    search_pitch=CONFIG.get("person_approach", {}).get("head_search", {}).get("pitch_command_deg", 0.),
    search_feedback_pitch=CONFIG.get("person_approach", {}).get("head_search", {}).get("expected_feedback_pitch_deg"),
    search_feedback_pitch_tolerance_deg=CONFIG.get("person_approach", {}).get("head_search", {}).get("feedback_pitch_tolerance_deg", .5),
    preference_path=ROOT / "data" / "head_tracking.json",
    playback_url=CONFIG.get("tts", {}).get("base_url", "http://127.0.0.1:8091").rstrip("/")
    + "/api/audio/playback",
)

APPROACH_CONFIG = CONFIG.get("person_approach", {})
APPROACH_ROS = ApproachRosTransport(APPROACH_CONFIG.get("ros", {}))
VISUAL_HEAD_CONFIG = APPROACH_CONFIG.get("visual_head_follow") or {}
APPROACH_SESSION = VendorInteractionSessionTransport(
    follow_observer=(lambda data: APPROACH_HEAD_FOLLOW.observe(data))
    if VISUAL_HEAD_CONFIG.get("enabled") is True else None,
)
APPROACH_PROFILE = ROOT / APPROACH_CONFIG.get("calibration_path", "data/approach-calibration.json")
APPROACH_PERCEPTION = None
_PERCEPTION_LOCK = threading.Lock()


def _perception():
    """Create the optional local observer once, without starting its poller."""
    global APPROACH_PERCEPTION
    with _PERCEPTION_LOCK:
        if APPROACH_PERCEPTION is None:
            from approach_perception import ApproachPerception
            APPROACH_PERCEPTION = ApproachPerception(
                VISION, SOUND_LOCALIZATION, APPROACH_ROS, STORE.audio_visual_target,
                profile_path=APPROACH_PROFILE, config=APPROACH_CONFIG)
        return APPROACH_PERCEPTION


def _sampling_perception():
    # Only active readers renew the history. Do not keep polling for the full
    # search timeout when a person is found immediately or search is cancelled.
    provider = _perception()
    provider.sample_for(3.)
    return provider


def _perception_status():
    # Preflight is also used by the UI. Reading it must not activate diagnostics.
    if APPROACH_PERCEPTION is not None:
        return APPROACH_PERCEPTION.status()
    try:
        profile_id = json.loads(APPROACH_PROFILE.read_text(encoding="utf-8")).get("profile_id")
        error = None
    except (OSError, ValueError, AttributeError) as exc:
        profile_id, error = None, str(exc)
    return {"running": False, "ready": False, "closed": False, "history_records": 0,
            "profile_id": profile_id, "profile_path": str(APPROACH_PROFILE), "profile_error": error,
            "blocking_reasons": ["perception_profile_invalid" if error else "perception_idle"]}


_DEVELOPMENT = APPROACH_CONFIG.get("development_motion") or {}
_VENDOR_POLAR = _DEVELOPMENT.get("enabled") is True and _DEVELOPMENT.get("perception_mode") == "vendor_polar"
APPROACH = ApproachController(
    None if _VENDOR_POLAR else _perception(), APPROACH_SESSION, APPROACH_ROS, MOTION, APPROACH_CONFIG,
    fixed_goal_bearing=lambda target, head: _perception().fixed_goal_bearing(target, head))
BASE_CONTROL_LOCK = threading.RLock()
HEAD_COMMAND = HeadCommand(
    AUDIT,
    publisher=ROS.publish_head_command,
    ready=ROS.head_command_ready,
    submission_lock=BASE_GATE_LOCK,
)


def _sound_gaze_control_status():
    return {"approach_state": APPROACH.snapshot().get("state"),
            "head_owner": HEAD_TRACKING.transport.snapshot(),
            "fullplan_owner": APPROACH_SESSION.snapshot()}


SOUND_GAZE = SoundGazeController(
    SOUND_LOCALIZATION.gaze_snapshot, _head_tracking_observation,
    lambda **kwargs: HEAD_COMMAND.move(**kwargs), HEAD_TRACKING.playback_reader,
    _sound_gaze_control_status, CONFIG.get("sound_gaze", {}),
    preference_path=ROOT / "data" / "sound_gaze.json",
)
BASE_CONTROL_EPOCH = 0
BASE_STOP_INFLIGHT = 0
STATE_BROADCAST_CONDITION = asyncio.Condition()
STATE_BROADCAST_VERSION = 0


def _approach_head_context():
    if BASE_STOP_INFLIGHT or MOTION.motion.emergency["active"] or MOTION.motion.is_busy():
        return None
    context = APPROACH.head_follow_context()
    if context is not None:
        owner = HEAD_TRACKING.transport.snapshot()
        if owner.get("owns_session") or owner.get("pending_start"):
            return None
    return context


APPROACH_HEAD_FOLLOW = (
    ApproachHeadFollow(_approach_head_context, APPROACH_ROS.head_sample, HEAD_COMMAND.move,
                       pitch_feedback_offset_deg=VISUAL_HEAD_CONFIG["pitch_feedback_offset_deg"])
    if VISUAL_HEAD_CONFIG.get("enabled") is True else None
)
STATE_BROADCAST_JSON = None
STATE_CLIENT_COUNT = 0


def _base_epoch():
    with BASE_GATE_LOCK:
        return BASE_CONTROL_EPOCH


def _check_base_gate(expected_epoch=None):
    with BASE_GATE_LOCK:
        if BASE_STOP_INFLIGHT:
            raise ApproachError("base_stopping", "停止操作仍在执行，新移动尚未启动。")
        if expected_epoch is not None and expected_epoch != BASE_CONTROL_EPOCH:
            raise ApproachError("cancelled_before_start", "排队中的移动请求已被停止操作取消。")


def _search_cancelled(epoch):
    with BASE_GATE_LOCK:
        return bool(BASE_STOP_INFLIGHT or epoch != BASE_CONTROL_EPOCH)


def _search_head(epoch):
    _check_base_gate(epoch)
    _sampling_perception()
    token = SOUND_GAZE.yield_head(19)
    try:
        return HEAD_TRACKING.search_once(timeout=18, vendor_timeout=6,
            cancelled=lambda: _search_cancelled(epoch))
    finally:
        SOUND_GAZE.release_head(token)


class ApproachRequest(BaseModel):
    utterance: dict
    # Omission uses the controller's configured native execution contract.
    stop_distance_m: float | None = Field(default=None, ge=0.3, le=2.0)
    client_request_id: str | None = Field(default=None, max_length=200)
    reason: str | None = Field(default=None, max_length=200)
    fixed_goal: bool = APPROACH_CONFIG.get("fixed_goal") is True


class ApproachResolveRequest(BaseModel):
    utterance: dict


class ApproachRouteAuditRequest(BaseModel):
    utterance: dict
    stop_distance_m: float = Field(default=1.2, ge=1.2, le=2.0)


class ApproachCancelRequest(BaseModel):
    operation_id: str | None = None
    reason: str = Field(default="operator cancelled approach", max_length=200)


class ApproachPreparationRequest(BaseModel):
    enabled: bool
    preparation_id: str | None = None


class MotionCommandRequest(BaseModel):
    command_id: str
    reason: str | None = None
    client_request_id: str | None = None
    duration_ms: int | None = None
    distance_m: float | None = Field(default=None, ge=0.05, le=3.0)


class MotionSequenceStep(BaseModel):
    action_id: str = Field(min_length=1, max_length=80)
    reason: str | None = Field(default=None, max_length=200)
    duration_ms: int | None = Field(default=None, ge=200, le=3000)


class MotionSequenceRequest(BaseModel):
    steps: list[MotionSequenceStep] = Field(min_length=2, max_length=8)
    reason: str | None = Field(default=None, max_length=200)
    client_request_id: str | None = Field(default=None, max_length=200)


class MotionSimpleRequest(BaseModel):
    reason: str | None = None
    client_request_id: str | None = None


class SoundGazeTargetRequest(BaseModel):
    speaker_id: str | None = Field(max_length=200)


class TTSRequest(BaseModel):
    text: str
    speed: int | None = None
    voice: str | None = None
    emotion: str = "neutral"
    speech_rate: float = 1.0
    reason: str | None = None
    client_request_id: str | None = None
    priority: str = "normal"
    interrupt: bool = False


class VolumeRequest(BaseModel):
    percent: int | None = None
    db_gain: float | None = None


class AudioAgentHeartbeat(BaseModel):
    instance_id: str
    label: str | None = None
    deployment_mode: str | None = None
    connector: dict = Field(default_factory=dict)
    gateway: dict = Field(default_factory=dict)


class HeadTrackingRequest(BaseModel):
    enabled: bool


class HeadTrackingPauseRequest(BaseModel):
    paused: bool


class SoundCalibrationRequest(BaseModel):
    label: str = Field(min_length=1, max_length=40)
    azimuth_deg: float = Field(ge=-180, le=180)
    duration_seconds: float = Field(default=4, ge=1, le=15)


async def _sound_gaze_speaker_events():
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    while True:
        try:
            async with connect("ws://127.0.0.1:8093/ws/speakers/events", open_timeout=3, proxy=None) as stream:
                async for raw in stream:
                    event = json.loads(raw)
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "speaker.identity.localized_candidate":
                        try:
                            await asyncio.to_thread(SOUND_GAZE.observe_speaker, event)
                        except Exception:
                            LOG.exception("target speaker gaze failed")
                    elif event.get("type") == "speaker.listening_target":
                        try:
                            await asyncio.to_thread(
                                SOUND_GAZE.set_target_speaker, event.get("speaker_id")
                            )
                        except Exception:
                            LOG.exception("could not synchronize listening target")
                    elif event.get("type") == "speaker.status":
                        target = event.get("listening_target")
                        if isinstance(target, dict):
                            try:
                                await asyncio.to_thread(
                                    SOUND_GAZE.set_target_speaker, target.get("speaker_id")
                                )
                            except Exception:
                                LOG.exception("could not restore listening target")
        except (OSError, asyncio.TimeoutError, ValueError, WebSocketException):
            pass
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(_):
    global APPROACH_PERCEPTION
    SYSTEM.start()
    ROS.start()
    MOTION.start()
    TTS.start()
    AUDIO.start()
    VISION.start()
    await asyncio.to_thread(HEAD_COMMAND.start)
    HEAD_TRACKING.start()
    SOUND_LOCALIZATION.start()
    SOUND_GAZE.start()
    await asyncio.to_thread(APPROACH_ROS.start)
    if APPROACH_HEAD_FOLLOW is not None:
        APPROACH_HEAD_FOLLOW.start()
    APPROACH_SESSION.start()
    speaker_events_task = asyncio.create_task(_sound_gaze_speaker_events(), name="dashboard-speaker-gaze")
    state_broadcast_task = asyncio.create_task(_state_broadcast_loop(), name="dashboard-state-broadcast")
    LOG.info("Dashboard started on %s:%d (motion control enabled)", CONFIG["host"], CONFIG["port"])
    try:
        yield
    finally:
        speaker_events_task.cancel()
        with suppress(asyncio.CancelledError):
            await speaker_events_task
        state_broadcast_task.cancel()
        with suppress(asyncio.CancelledError):
            await state_broadcast_task
        if APPROACH_HEAD_FOLLOW is not None:
            await asyncio.gather(asyncio.to_thread(APPROACH_HEAD_FOLLOW.close), asyncio.to_thread(APPROACH.close))
        else:
            await asyncio.to_thread(APPROACH.close)
        await asyncio.to_thread(APPROACH_SESSION.close)
        if APPROACH_PERCEPTION is not None:
            await asyncio.to_thread(APPROACH_PERCEPTION.close)
            if _VENDOR_POLAR:
                APPROACH_PERCEPTION = None
        await asyncio.to_thread(APPROACH_ROS.close)
        await asyncio.to_thread(SOUND_GAZE.close)
        SOUND_LOCALIZATION.stop()
        await asyncio.to_thread(HEAD_TRACKING.close)
        await asyncio.to_thread(HEAD_COMMAND.close)
        await asyncio.to_thread(SEQUENCES.close)
        VISION.stop()
        TTS.stop()
        MOTION.shutdown()
        AUDIO.stop()
        ROS.stop()
        SYSTEM.stop()
        LOG.info("Dashboard stopped")


app = FastAPI(title="Zeroth M1 Dashboard", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def _state_payload(include_history=False):
    snapshot = STORE.snapshot(include_history=include_history)
    snapshot["battery_status"] = STORE.battery_status()
    snapshot["vehicle_status"] = STORE.vehicle_status()
    snapshot["motion_control"] = MOTION.status()
    snapshot["tts"] = TTS.cached_status()
    snapshot["head_tracking"] = HEAD_TRACKING.snapshot()
    snapshot["sound_localization"] = SOUND_LOCALIZATION.snapshot()
    snapshot["sound_gaze"] = SOUND_GAZE.snapshot()
    snapshot["person_approach"] = APPROACH.snapshot()
    _apply_audio_proxy(snapshot)
    return snapshot


def _encode_live_state():
    """Build one compact JSON payload shared by every live-state client."""
    return json.dumps(_state_payload(), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


async def _state_broadcast_loop():
    global STATE_BROADCAST_JSON, STATE_BROADCAST_VERSION
    interval = 1.0 / CONFIG["push_rate_hz"]
    while True:
        started = time.monotonic()
        try:
            # Building and serializing the full live snapshot at 10 Hz is
            # useful only while at least one WebSocket consumer exists.  The
            # robot otherwise spent a full CPU core producing discarded JSON,
            # which delayed perception/timing diagnostics.
            if STATE_CLIENT_COUNT <= 0:
                await asyncio.sleep(interval)
                continue
            payload = await asyncio.to_thread(_encode_live_state)
            async with STATE_BROADCAST_CONDITION:
                STATE_BROADCAST_JSON = payload
                STATE_BROADCAST_VERSION += 1
                STATE_BROADCAST_CONDITION.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("live state broadcast update failed")
        await asyncio.sleep(max(0.001, interval - (time.monotonic() - started)))


async def _next_live_state(after_version):
    async with STATE_BROADCAST_CONDITION:
        await STATE_BROADCAST_CONDITION.wait_for(
            lambda: STATE_BROADCAST_JSON is not None and STATE_BROADCAST_VERSION != after_version
        )
        return STATE_BROADCAST_VERSION, STATE_BROADCAST_JSON


def _apply_audio_proxy(snapshot):
    """麦克风状态改为跟随 audio_service，避免用代理轮询频率冒充真实输入帧率。"""
    audio = AUDIO.snapshot()
    sensor = (snapshot.get("sensors") or {}).get("audio")
    if sensor is None:
        return
    age_ms = audio.get("last_frame_age_ms")
    online = bool(audio.get("online"))
    if online:
        status = "online"
    elif audio.get("error_code"):
        status = "offline"
    else:
        status = "no_data"
    sensor["status"] = status
    sensor["rate_hz"] = audio.get("input_rate_hz")
    sensor["age_seconds"] = round(age_ms / 1000.0, 3) if (online and age_ms is not None) else None
    sensor["source"] = "audio_service"
    sensor.setdefault("summary", {})["source_localization"] = SOUND_LOCALIZATION.snapshot()
    topic = sensor.get("topic")
    if isinstance(topic, dict):
        topic["status"] = status
        topic["rate_hz"] = audio.get("input_rate_hz")
        topic["age_seconds"] = sensor["age_seconds"]
        topic["count"] = audio.get("packet_count")


def _actor(request):
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _control_error(error):
    return JSONResponse(status_code=error.status_code, content={
        "accepted": False,
        "error": error.as_dict(),
    })


def _command_result(result):
    status_code = 200 if result.get("accepted") else 502
    return JSONResponse(status_code=status_code, content=result)


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/expression")
async def expression_status():
    status, body = await asyncio.to_thread(VISION._call, "GET", "/api/expression")
    return JSONResponse(status_code=status, content=body)


@app.post("/api/expression")
async def expression_update(payload: dict):
    status, body = await asyncio.to_thread(VISION._call, "POST", "/api/expression", payload)
    return JSONResponse(status_code=status, content=body)


@app.get("/api/health")
async def health():
    snapshot = STORE.snapshot()
    motion = MOTION.status()
    tts = TTS.cached_status()
    return {
        "status": "ok",
        "pid": os.getpid(),
        "read_only": False,
        "ros": snapshot["ros"]["status"],
        "uptime_seconds": round(snapshot["service_uptime_seconds"], 3),
        "server_time": snapshot["server_time"],
        "service": snapshot["system"].get("service", {}),
        "bpu": snapshot["system"].get("bpu", {"available": False}),
        "control": {
            "enabled": True,
            "vendor_service": motion["vendor_service"],
            "emergency_active": motion["emergency"]["active"],
        },
        "tts": {
            "enabled": tts["enabled"],
            "backend": "audio_service",
            "backend_url": tts["service"]["url"],
            "backend_online": tts["online"],
            "model": tts["engine"].get("model"),
            "voice": tts["engine"].get("voice"),
            "engine_available": tts["engine"]["available"],
            "topic": tts["engine"].get("topic"),
        },
        "audio": {
            "backend": "audio_service",
            "backend_url": AUDIO.base_url,
            "service_online": AUDIO.service_online,
            "ws_connected": AUDIO.ws_connected,
            "topic": AUDIO.topic,
        },
        "vision": VISION.cached_status(),
    }


@app.get("/api/metadata")
async def metadata():
    # Metadata is the only normal consumer of the complete graph. Refresh it
    # here on demand instead of enumerating every ROS entity every two seconds.
    await asyncio.to_thread(ROS.refresh_graph)
    return STORE.metadata()


@app.post("/api/ros/graph/refresh")
async def refresh_ros_graph():
    return await asyncio.to_thread(ROS.refresh_graph)


@app.get("/api/state")
async def state():
    return _state_payload(include_history=True)


@app.get("/api/state/current")
async def current_state():
    """Return the live snapshot without the high-volume history series."""
    return _state_payload(include_history=False)


@app.get("/api/vehicle/status")
async def vehicle_status():
    return STORE.vehicle_status()


@app.get("/api/camera/frame")
async def camera_frame():
    # Keep one-shot clients working while the ROS camera subscription is on demand.
    ROS.add_camera_viewer()
    try:
        deadline = time.monotonic() + 1.5
        jpeg, mono = ROS.get_latest_jpeg()
        while jpeg is None and time.monotonic() < deadline:
            await asyncio.sleep(0.04)
            jpeg, mono = ROS.get_latest_jpeg()
    finally:
        ROS.remove_camera_viewer()
    if jpeg is None or mono is None:
        return Response(status_code=503, headers={"Cache-Control": "no-store"})
    age = time.monotonic() - mono
    return Response(content=jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Frame-Age-Seconds": f"{age:.3f}"})


@app.get("/api/camera/stream")
async def camera_stream():
    return CameraStream(ROS)


@app.get("/api/vision/status")
async def vision_status():
    return await asyncio.to_thread(VISION.status, True)


@app.get("/api/vision/detections/latest")
async def vision_latest_detection():
    status, data = await asyncio.to_thread(VISION.latest_detection)
    return JSONResponse(status_code=status, content=data)


@app.get("/api/vision/tracks/latest")
async def vision_latest_tracks():
    status, data = await asyncio.to_thread(VISION.latest_tracks)
    return JSONResponse(status_code=status, content=data)


@app.post("/api/vision/processors/object_detection/start")
async def vision_start_detection():
    status, data = await asyncio.to_thread(VISION.control_detection, "start")
    return JSONResponse(status_code=status, content=data)


@app.post("/api/vision/processors/object_detection/stop")
async def vision_stop_detection():
    status, data = await asyncio.to_thread(VISION.control_detection, "stop")
    return JSONResponse(status_code=status, content=data)


@app.get("/api/audio/level")
async def audio_level():
    """代理 audio_service /api/audio/level；服务离线时返回结构化 503。"""
    AUDIO.touch()
    payload = AUDIO.snapshot()
    if not payload.get("proxy", {}).get("service_online"):
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/api/audio/source-localization")
async def audio_source_localization():
    return SOUND_LOCALIZATION.snapshot()


@app.get("/api/approach/status")
async def approach_status(operation_id: str | None = None):
    try:
        return APPROACH.snapshot(operation_id)
    except ApproachError as error:
        return _control_error(error)


@app.get("/api/approach/diagnostics/observations")
async def approach_diagnostic_observations(seconds: float = 2., latest_only: bool = False, sample: bool = False):
    """Read cached metadata. Explicit sampling renews a short window without moving hardware."""
    try:
        provider = await asyncio.to_thread(_perception)
        if sample and .5 <= seconds <= 3.:
            provider.sample_for(3.)
        return await asyncio.to_thread(
            provider.diagnostic_observations,
            recent_seconds=seconds, latest_only=latest_only)
    except ValueError as error:
        return JSONResponse(status_code=422, content={"error": str(error)})


@app.post("/api/approach/resolve")
async def approach_resolve(payload: ApproachResolveRequest):
    """Bind one captured call to a static person candidate; never moves."""
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={
            "status": "needs_target",
            "reason": "approach_busy",
            "movement_requested": False,
            "movement_started": False,
        })
    return await asyncio.to_thread(_perception().resolve_call, payload.utterance)


@app.post("/api/approach/direction")
async def approach_direction(payload: ApproachResolveRequest):
    """Bind this call to a coarse front-hemisphere direction; never moves."""
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={
            "schema": "m1-call-direction/v1",
            "available": False,
            "reason": "approach_busy",
            "movement_requested": False,
            "movement_started": False,
            "head_command_requested": False,
        })
    return await asyncio.to_thread(_perception().resolve_sound_direction, payload.utterance)


@app.post("/api/approach/prelock")
async def approach_prelock(payload: ApproachResolveRequest):
    """Run bounded vendor head search, then prelock without base motion."""
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={
            "schema": "m1-caller-prelock/v1", "status": "not_found",
            "reason": "approach_busy", "movement_requested": False,
            "movement_started": False, "motion_ready": False,
        })
    try:
        epoch = _base_epoch()
        head_search = await asyncio.to_thread(_search_head, epoch)
        _check_base_gate(epoch)
    except (RuntimeError, ValueError) as error:
        return JSONResponse(status_code=409, content={
            "schema": "m1-caller-prelock/v1", "status": "not_found",
            "reason": "vendor_head_search_failed", "detail": str(error),
            "movement_requested": False, "movement_started": False, "motion_ready": False,
        })
    preparation = None
    try:
        preparation = await asyncio.to_thread(APPROACH_SESSION.prepare_perception, timeout=2)
        _sampling_perception()
        # The producer must publish a frame newer than the enable response.
        await asyncio.sleep(.8)
        _check_base_gate(epoch)
        result = await asyncio.to_thread(
            _perception().prelock_call, payload.utterance,
            vendor_head_search=head_search)
        result["vendor_head_search"] = copy.deepcopy(head_search)
        result["vendor_preparation"] = copy.deepcopy(preparation)
        return result
    except (RuntimeError, ValueError) as error:
        return JSONResponse(status_code=409, content={
            "schema": "m1-caller-prelock/v1", "status": "not_found",
            "reason": "vendor_perception_preparation_failed",
            "detail": str(error), "movement_requested": False,
            "movement_started": False, "motion_ready": False,
        })
    finally:
        if isinstance(preparation, dict):
            with suppress(RuntimeError, ValueError):
                await asyncio.to_thread(
                    APPROACH_SESSION.stop_preparation,
                    preparation_id=preparation.get("preparation_id"), timeout=2)


@app.get("/api/approach/preflight")
async def approach_preflight():
    # Inspection only: never starts a vendor interaction session or moves a base.
    return {"controller": APPROACH.snapshot(), "perception": await asyncio.to_thread(_perception_status),
            "sensors": await asyncio.to_thread(APPROACH_ROS.sensor_snapshot, include_histories=False),
            "ros": await asyncio.to_thread(APPROACH_ROS.status), "native_session": APPROACH_SESSION.snapshot(),
            "visual_head_follow": APPROACH_HEAD_FOLLOW.snapshot() if APPROACH_HEAD_FOLLOW else None,
            "motion": MOTION.status()}


@app.get("/api/approach/route-audit")
async def approach_route_audit(stop_distance_m: float = 1.2):
    """Inspect the latest association; without an explicit call it cannot be ready."""
    sensors = await asyncio.to_thread(
        APPROACH_ROS.sensor_snapshot, include_transforms=False, include_histories=False
    )
    return audit_geometric_route(
        _perception().snapshot(), sensors,
        _perception().profile.get("geometric_motion_route") or {},
        stop_distance_m=stop_distance_m,
    )


@app.post("/api/approach/route-audit")
async def approach_route_audit_for_call(payload: ApproachRouteAuditRequest):
    """Resolve exactly one captured call and audit its route without moving."""
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={
            "schema": "m1-geometric-route-audit/v1",
            "dry_run_only": True,
            "dry_run_ready": False,
            "movement_requested": False,
            "movement_started": False,
            "movement_authorized": False,
            "blocking_reasons": ["approach_busy"],
        })
    resolved = await asyncio.to_thread(_perception().resolve_call, payload.utterance)
    sensors = await asyncio.to_thread(
        APPROACH_ROS.sensor_snapshot, include_transforms=False, include_histories=False
    )
    association = resolved.get("association") if isinstance(resolved, dict) else None
    result = audit_geometric_route(
        association, sensors,
        _perception().profile.get("geometric_motion_route") or {},
        stop_distance_m=payload.stop_distance_m,
        call_event_id=resolved.get("call_event_id") if isinstance(resolved, dict) else None,
    )
    result["call_resolution"] = {
        "status": resolved.get("status") if isinstance(resolved, dict) else "needs_target",
        "reason": resolved.get("reason") if isinstance(resolved, dict) else "call_resolution_unavailable",
        "blocking_reasons": (copy.deepcopy(resolved.get("blocking_reasons") or [])
                             if isinstance(resolved, dict) else ["call_resolution_unavailable"]),
    }
    return result


@app.get("/api/approach/sensors")
async def approach_sensors(minpoststopseq: int | None = None, since_mono: float | None = None,
                           include_histories: bool = False, include_camera_headers: bool = False):
    if include_camera_headers:
        camera_header_fresh = await asyncio.to_thread(APPROACH_ROS.collect_camera_source_header)
    sensors = await asyncio.to_thread(
        APPROACH_ROS.sensor_snapshot, include_histories=include_histories
    )
    payload = {"server_mono": time.monotonic(), "sensors": sensors}
    if include_camera_headers:
        payload["camera_source_header_fresh"] = camera_header_fresh
    if minpoststopseq is not None or since_mono is not None:
        payload["fresh_stop"] = APPROACH_ROS.fresh_stopped(minpoststopseq, since_mono=since_mono)
    return payload


@app.post("/api/approach/calibration/preparation")
async def approach_prepare_calibration(payload: ApproachPreparationRequest):
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={"accepted": False, "error": {"code": "approach_busy", "message": "接近任务执行期间不能开始联合采样。"}})
    try:
        if payload.enabled:
            return await asyncio.to_thread(APPROACH_SESSION.prepare_perception, timeout=2)
        return await asyncio.to_thread(APPROACH_SESSION.stop_preparation, preparation_id=payload.preparation_id, timeout=2)
    except (RuntimeError, ValueError) as error:
        return JSONResponse(status_code=409, content={"accepted": False, "error": {"code": "perception_preparation_failed", "message": str(error)}})


@app.get("/api/approach/calibration/sample")
async def approach_calibration_sample():
    if APPROACH.snapshot().get("active"):
        return JSONResponse(status_code=409, content={"error": {"code": "approach_busy", "message": "接近任务执行期间不能开始联合采样。"}})
    tracks, source, camera_header_fresh, speech_timing, sound = await asyncio.gather(
        asyncio.to_thread(VISION.latest_tracks),
        asyncio.to_thread(VISION._call, "GET", "/api/vision/debug/source/latest"),
        asyncio.to_thread(APPROACH_ROS.collect_camera_source_header),
        asyncio.to_thread(_speech_capture_timing),
        asyncio.to_thread(SOUND_LOCALIZATION.snapshot),
    )
    sensors = await asyncio.to_thread(APPROACH_ROS.sensor_snapshot, include_transforms=False, include_histories=False)
    from approach_perception import bind_vision_capture_header
    bound_vision = bind_vision_capture_header(tracks[1], sensors)
    sensors = _compact_approach_calibration_sensors(sensors)
    return {"server_mono": time.monotonic(), "server_time_ms": time.time()*1000,
            "vision": bound_vision, "vision_http_status": tracks[0],
            "detector_source": source[1], "detector_http_status": source[0],
            "sound": _compact_approach_calibration_sound(sound),
            "native_target": STORE.audio_visual_target(),
            "speech_capture_timing": speech_timing,
            "camera_source_header_fresh": camera_header_fresh,
            "sensors": sensors, "calibration_role": "joint_sensor_evidence", "pcm_recorded": False}


def _compact_approach_calibration_sensors(value):
    """Remove histories that are not evidence for the current sample."""
    if not isinstance(value, dict):
        return {}
    allowed = {
        "camera_source_header", "vehicle", "head", "camera", "business",
        "business_event", "scan", "odometry", "odom", "pose", "transforms",
        "microphone_to_base_verified", "odometry_start_policy",
    }
    return {key: copy.deepcopy(item) for key, item in value.items() if key in allowed}


def _compact_approach_calibration_sound(value):
    """Keep current localization evidence, not service history/model diagnostics."""
    if not isinstance(value, dict):
        return {}
    allowed = {
        "valid", "reason", "azimuth_deg", "elevation_deg", "quality_score",
        "quality_is_probability", "frame", "geometry_version", "calibrated",
        "calibrated_scope", "resolution_deg", "label", "source",
        "candidate_accepted", "candidate_label", "warmup", "dsp_processed",
        "dsp_reason", "analysis_window", "observation_reference",
        "noise_profile_id", "processing_version", "pairs", "pairs_tdoa_samples",
        "raw_tdoa_samples", "pair_coherence", "pair_peak_ratio",
        "pair_peak_ratios", "tdoa_consistency_samples", "channel_levels_db",
        "level_db", "snr_db", "speech_band_level_db", "spectral_effective_bins",
        "clip_ratio", "speech_active", "speech_activity_estimate",
        "spatial_peak_ratio", "stable_frames", "observation_age_ms",
        "recent_observation",
    }
    return {key: copy.deepcopy(item) for key, item in value.items() if key in allowed}


def _speech_capture_timing():
    fields = {"type", "occurred_at", "speaker_turn_id", "audio_instance_id", "audio_start_sequence",
              "audio_end_sequence", "sequence_end_inclusive", "audio_timing_available", "audio_timing_reason",
              "audio_start_captured_mono", "audio_end_captured_mono", "audio_start_time_ms", "audio_end_time_ms",
              "audio_timing_source", "audio_timing_uncertainty_ms", "audio_rechunk_uncertainty_ms",
              "audio_upstream_latency_verified", "audio_timing_evidence_id", "audio_discontinuity"}
    fields.add("audio_timing_note")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:8093/api/speakers/status", timeout=.7) as response:
            raw = response.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            raise ValueError("speaker_status_too_large")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("speaker_status_invalid")
        events = [{key: event[key] for key in fields if key in event}
                  for event in value.get("recent_events", []) if isinstance(event, dict)
                  and event.get("type") in {"speaker.turn.started", "speaker.turn.ended", "speaker.identity"}]
        return {"available": True, "events": events, "source": "audio_input_service_capture_sequence_metadata"}
    except (OSError, ValueError, TypeError) as error:
        return {"available": False, "events": [], "reason": str(error)}


def _start_approach(payload, actor, control_epoch=None, vendor_head_search=None):
    with BASE_CONTROL_LOCK:
        _check_base_gate(control_epoch)
        if SEQUENCES.active():
            raise ApproachError("motion_busy", "A motion sequence is already in progress.")
        motion = MOTION.status()
        command = motion.get("command") or {}
        if motion.get("emergency", {}).get("active"):
            raise ApproachError("emergency_active", "机器人急停仍处于激活状态。")
        if command and command.get("phase") not in ("completed", "timed_out", "state_mismatch", "cancelled", "failed", "vendor_rejected", "connection_failed"):
            raise ApproachError("motion_busy", "已有运动任务正在执行。")
        # Release persistent HeadOnly before FullPlan. Sound gaze continues
        # during caller acquisition and yields when FullPlan actually starts.
        sensors = APPROACH_ROS.sensor_snapshot(include_transforms=False, include_histories=False,
                                               cache_keys=("business",))
        business = sensors.get("business", {})
        if (business.get("is_on_car") in (1, True)
                and business.get("is_on_charger") in (0, False)
                and business.get("is_charging") in (0, False)):
            HEAD_TRACKING.yield_head(30)
        _check_base_gate(control_epoch)
        if not _VENDOR_POLAR:
            _sampling_perception()
        return APPROACH.start(
            payload.utterance, payload.stop_distance_m, payload.client_request_id,
            payload.reason, actor, vendor_head_search=vendor_head_search, fixed_goal=payload.fixed_goal)


@app.post("/api/approach/start")
async def approach_start(payload: ApproachRequest, request: Request):
    try:
        control_epoch = _base_epoch()
        if payload.fixed_goal:
            navigation = await asyncio.to_thread(APPROACH_ROS.status)
            if navigation.get("ready") is not True:
                return JSONResponse(status_code=409, content={"accepted": False, "started": False,
                    "reason": "fixed_goal_navigation_unavailable",
                    "blocking_reasons": navigation.get("blocking_reasons", []),
                    "error": {"code": "fixed_goal_navigation_unavailable", "message": "厂家固定点导航未就绪。"}})
        head_search = None
        if payload.utterance.get("selection_mode") != "current_view":
            sensors = await asyncio.to_thread(
                APPROACH_ROS.sensor_snapshot, include_transforms=False, include_histories=False)
            business = sensors.get("business") or {}
            if (business.get("is_on_car") in (1, True)
                    and business.get("is_on_charger") in (0, False)
                    and business.get("is_charging") in (0, False)):
                head_search = await asyncio.to_thread(_search_head, control_epoch)
        result = await asyncio.to_thread(
            _start_approach, payload, _actor(request), control_epoch, head_search)
        if result.get("accepted") is not True:
            return JSONResponse(status_code=409, content={**result, "error": {
                "code": result.get("reason") or "approach_not_ready",
                "message": "接近任务尚未启动，请查看目标关联和小车就绪状态。",
            }})
        return JSONResponse(status_code=202, content=result)
    except ApproachError as error:
        return _control_error(error)
    except RuntimeError as error:
        return JSONResponse(status_code=409, content={"accepted": False, "error": {"code": "head_tracking_busy", "message": str(error)}})


@app.post("/api/approach/cancel")
async def approach_cancel(payload: ApproachCancelRequest):
    try:
        return await asyncio.to_thread(APPROACH.cancel, payload.reason, payload.operation_id)
    except ApproachError as error:
        return _control_error(error)


def _manual_motion(payload, actor, control_epoch=None, sequence_id=None):
    with BASE_CONTROL_LOCK:
        _check_base_gate(control_epoch)
        if SEQUENCES.active() and SEQUENCES.snapshot().get("sequence_id") != sequence_id:
            raise MotionControlError("A motion sequence is already in progress", 409, "sequence_busy")
        active = APPROACH.snapshot()
        if active.get("active"):
            stopped = APPROACH.cancel("manual motion override", wait=True)
            if (stopped.get("physical_stop_confirmed") is not True
                    or stopped.get("native_stop_confirmed") is not True):
                raise MotionControlError("Approach stop has not been confirmed", 409, "approach_stop_unconfirmed")
        native = APPROACH_SESSION.snapshot()
        business = (APPROACH_ROS.sensor_snapshot(
            include_transforms=False, include_histories=False
        ).get("business") or {})
        if (native.get("owns_session") or native.get("pending_start") or native.get("cleanup_pending")
                or native.get("acceptance_outstanding")
                or native.get("external_full_active")
                or business.get("in_audio_track") in (1, True)):
            raise MotionControlError("Vendor interaction session has not released movement control", 409, "approach_control_owned")
        definition = MOTION.commands.get(payload.command_id, {})
        if definition.get("physical_effect", {}).get("head"):
            HEAD_TRACKING.yield_head(float(definition.get("timeout_seconds", 10)) + 1)
            SOUND_GAZE.yield_head(float(definition.get("timeout_seconds", 10)) + 1)
        _check_base_gate(control_epoch)
        return MOTION.command(payload.command_id, payload.client_request_id, payload.reason, actor,
                              payload.duration_ms / 1000.0 if payload.duration_ms is not None else None,
                              payload.distance_m)


def _execute_sequence_step(step, actor, control_epoch, sequence_id, index):
    payload = MotionCommandRequest(
        command_id=step["action_id"],
        reason=step.get("reason") or "motion sequence step",
        client_request_id=f"{sequence_id}:{index}",
        duration_ms=step.get("duration_ms"),
    )
    return _manual_motion(payload, actor, control_epoch, sequence_id=sequence_id)


SEQUENCES = MotionSequenceController(_execute_sequence_step, MOTION.status)


@app.get("/api/audio/localization")
async def sound_localization_status():
    return SOUND_LOCALIZATION.snapshot()


@app.get("/api/audio/localization/calibration")
async def sound_localization_calibration():
    status, body = await asyncio.to_thread(SOUND_LOCALIZATION.calibration)
    return JSONResponse(status_code=status, content=body)


@app.post("/api/audio/localization/calibration/start")
async def sound_localization_calibration_start(payload: SoundCalibrationRequest):
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    status, body = await asyncio.to_thread(SOUND_LOCALIZATION.control_calibration, "start", data)
    return JSONResponse(status_code=status, content=body)


@app.post("/api/audio/localization/calibration/commit")
async def sound_localization_calibration_commit():
    status, body = await asyncio.to_thread(SOUND_LOCALIZATION.control_calibration, "commit")
    return JSONResponse(status_code=status, content=body)


@app.post("/api/audio/localization/calibration/reset")
async def sound_localization_calibration_reset():
    status, body = await asyncio.to_thread(SOUND_LOCALIZATION.control_calibration, "reset")
    return JSONResponse(status_code=status, content=body)


@app.post("/api/audio/localization/geometry/commit")
async def sound_localization_geometry_commit(payload: dict):
    status, body = await asyncio.to_thread(SOUND_LOCALIZATION.commit_geometry, payload)
    return JSONResponse(status_code=status, content=body)


@app.get("/api/audio/head-tracking")
async def head_tracking_status():
    return HEAD_TRACKING.snapshot()


@app.get("/api/audio/sound-gaze")
async def sound_gaze_status():
    return SOUND_GAZE.snapshot()


def _speaker_service_request(path, *, method="GET", payload=None):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:8093{path}",
        data=body,
        method=method,
        headers={} if body is None else {"Content-Type": "application/json"},
    )
    with opener.open(request, timeout=.7) as response:
        return json.load(response)


def _sound_gaze_speaker_profiles():
    payload = _speaker_service_request("/api/speakers")
    return [{"speaker_id": item["speaker_id"], "display_name": item["display_name"]}
            for item in payload["items"]]


def _sound_gaze_listening_target():
    return _speaker_service_request("/api/speakers/listening-target")


def _set_sound_gaze_listening_target(speaker_id):
    return _speaker_service_request(
        "/api/speakers/listening-target",
        method="PUT",
        payload={"speaker_id": speaker_id},
    )


@app.get("/api/audio/sound-gaze/target")
async def sound_gaze_target():
    try:
        profiles = await asyncio.to_thread(_sound_gaze_speaker_profiles)
        listening = await asyncio.to_thread(_sound_gaze_listening_target)
    except (OSError, ValueError, KeyError, TypeError):
        profiles = None
        listening = None
    speaker_id = (listening or {}).get("speaker_id")
    if listening is not None and speaker_id != SOUND_GAZE.snapshot()["target_speaker_id"]:
        try:
            await asyncio.to_thread(SOUND_GAZE.set_target_speaker, speaker_id)
        except OSError:
            LOG.exception("could not restore sound gaze target")
    return {"speaker_id": speaker_id if listening is not None
            else SOUND_GAZE.snapshot()["target_speaker_id"],
            "conversation_filter_enabled": bool((listening or {}).get("enabled")),
            "profiles": profiles or [], "profiles_available": profiles is not None}


@app.put("/api/audio/sound-gaze/target")
async def set_sound_gaze_target(payload: SoundGazeTargetRequest):
    speaker_id = (payload.speaker_id or "").strip() or None
    if speaker_id is not None:
        try:
            profiles = await asyncio.to_thread(_sound_gaze_speaker_profiles)
        except (OSError, ValueError, KeyError, TypeError):
            return JSONResponse(status_code=503, content={
                "error": {"code": "speaker_profiles_unavailable", "message": "声纹档案暂时无法读取。"},
            })
        if not any(profile["speaker_id"] == speaker_id for profile in profiles):
            return JSONResponse(status_code=404, content={
                "error": {"code": "speaker_not_found", "message": "这个声纹档案已不存在，请刷新列表。"},
            })
    previous = SOUND_GAZE.snapshot()["target_speaker_id"]
    try:
        listening = await asyncio.to_thread(_set_sound_gaze_listening_target, speaker_id)
    except (OSError, ValueError, KeyError, TypeError):
        LOG.exception("could not save dialogue listening target")
        return JSONResponse(status_code=503, content={
            "error": {"code": "listening_target_save_failed",
                      "message": "保存对话说话人目标失败。"},
        })
    try:
        status = await asyncio.to_thread(SOUND_GAZE.set_target_speaker, speaker_id)
    except OSError:
        LOG.exception("could not save sound gaze speaker target")
        try:
            await asyncio.to_thread(_set_sound_gaze_listening_target, previous)
        except Exception:
            LOG.exception("could not roll back dialogue listening target")
        return JSONResponse(status_code=503, content={
            "error": {"code": "target_save_failed", "message": "保存转头目标失败。"},
        })
    return {"speaker_id": status["target_speaker_id"],
            "conversation_filter_enabled": bool(listening.get("enabled"))}


@app.post("/api/audio/head-tracking")
async def head_tracking_enable(payload: HeadTrackingRequest):
    try:
        return await asyncio.to_thread(HEAD_TRACKING.set_enabled, payload.enabled)
    except Exception as error:
        return JSONResponse(status_code=503, content={
            "error": {"code": "head_tracking_failed", "message": str(error)},
            "head_tracking": HEAD_TRACKING.snapshot(),
        })


@app.post("/api/audio/head-tracking/pause")
async def head_tracking_pause(payload: HeadTrackingPauseRequest):
    try:
        return await asyncio.to_thread(HEAD_TRACKING.set_paused, payload.paused)
    except Exception as error:
        return JSONResponse(status_code=503, content={
            "error": {"code": "head_tracking_failed", "message": str(error)},
            "head_tracking": HEAD_TRACKING.snapshot(),
        })


@app.get("/api/audio/services")
async def audio_services():
    """聚合 audio_service 当前输入、处理、TTS 和播放组件。"""
    payload = await asyncio.to_thread(TTS.audio_services)
    agent = AUDIO_AGENT.snapshot()
    payload["audio_agent"] = agent
    payload.setdefault("summary", {})["agent_online"] = agent["online"]
    payload.setdefault("services", []).append(AUDIO_AGENT.service_card())
    return JSONResponse(status_code=200 if payload.get("online") else 503, content=payload)


@app.get("/api/audio/agent/status")
async def audio_agent_status():
    return AUDIO_AGENT.snapshot()


@app.post("/api/audio/agent/heartbeat")
async def audio_agent_heartbeat(payload: AudioAgentHeartbeat):
    public = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    return AUDIO_AGENT.update(public)


@app.get("/api/tts/status")
async def tts_status():
    return await asyncio.to_thread(TTS.status, True)


@app.post("/api/tts/speak")
async def tts_speak(payload: TTSRequest, request: Request):
    try:
        result = await asyncio.to_thread(
            TTS.speak,
            payload.text,
            payload.speed,
            payload.client_request_id,
            payload.reason,
            _actor(request),
            payload.priority,
            payload.interrupt,
            payload.voice,
            payload.emotion,
            payload.speech_rate,
        )
    except TTSRequestError as error:
        return JSONResponse(status_code=error.status_code, content={
            "accepted": False,
            "error": error.as_dict(),
        })
    return JSONResponse(status_code=202, content=result)


@app.post("/api/tts/stop")
async def tts_stop():
    try:
        result = await asyncio.to_thread(TTS.stop_playback)
    except TTSRequestError as error:
        return JSONResponse(status_code=error.status_code, content={
            "ok": False,
            "error": error.as_dict(),
        })
    return result


@app.get("/api/tts/history")
async def tts_history(limit: int = 10):
    items = await asyncio.to_thread(TTS.history, limit)
    return {"items": items, "backend": "audio_service"}


@app.get("/api/audio/volume")
async def audio_volume():
    return await asyncio.to_thread(VOLUME.status)


@app.post("/api/audio/volume")
async def set_audio_volume(payload: VolumeRequest):
    try:
        if (payload.percent is None) == (payload.db_gain is None):
            raise VolumeError("invalid_volume", "percent 和 db_gain 必须且只能提供一个")
        if payload.db_gain is not None:
            result = await asyncio.to_thread(VOLUME.set_db_gain, payload.db_gain)
        else:
            result = await asyncio.to_thread(VOLUME.set_percent, payload.percent)
    except VolumeError as error:
        return JSONResponse(status_code=error.status_code, content={
            "ok": False,
            "error": error.as_dict(),
        })
    return {"ok": True, **result}


@app.websocket("/ws/audio/pcm")
async def websocket_audio_pcm(websocket: WebSocket):
    """Agent-facing PCM stream, now proxied from audio_service's 20 ms frames."""
    await websocket.accept()
    AUDIO.stream_connected()

    async def wait_for_disconnect():
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    disconnected = asyncio.create_task(wait_for_disconnect())
    sequence = 0
    metadata_sent_for = None
    try:
        while not disconnected.done():
            snapshot = AUDIO.snapshot()
            if not snapshot.get("proxy", {}).get("service_online"):
                # 先判在线再取缓存帧：避免离线时把上一段音频当成实时流下发
                await websocket.send_json({
                    "type": "audio_unavailable",
                    "code": "audio_service_unavailable",
                    "message": snapshot.get("error_detail") or "audio_service 离线",
                })
                await websocket.close(code=1013)
                return
            packet = AUDIO.packet_after(sequence)
            if packet is None:
                await asyncio.sleep(0.01)
                continue
            sequence = packet["sequence"]
            stream_format = (
                packet["encoding"], packet["sample_rate_hz"],
                packet["bits_per_sample"], packet["channels"], packet["chunk_bytes"],
            )
            if stream_format != metadata_sent_for:
                await websocket.send_json({
                    "type": "audio_start",
                    "encoding": packet["encoding"],
                    "sample_rate_hz": packet["sample_rate_hz"],
                    "bits_per_sample": packet["bits_per_sample"],
                    "channels": packet["channels"],
                    "chunk_bytes": packet["chunk_bytes"],
                    "frame_duration_ms": packet.get("frame_duration_ms") or round(
                        packet["chunk_bytes"] / 2 / packet["channels"]
                        / packet["sample_rate_hz"] * 1000, 3),
                    "delivery": "latest-frame",
                    "source": "audio_service",
                    "proxy_delivery": "pcm_16000_16_1/20ms",
                })
                metadata_sent_for = stream_format
            await websocket.send_bytes(packet["data"])
    except (WebSocketDisconnect, RuntimeError):
        return
    finally:
        AUDIO.stream_disconnected()
        disconnected.cancel()
        await asyncio.gather(disconnected, return_exceptions=True)


@app.get("/api/motion/capabilities")
async def motion_capabilities():
    return MOTION.capabilities()


@app.get("/api/motion/status")
async def motion_status():
    return MOTION.status()


@app.get("/api/motion/sequence/status")
async def motion_sequence_status(sequence_id: str | None = None):
    return SEQUENCES.snapshot(sequence_id)


@app.get("/api/motion/history")
async def motion_history(limit: int = 100):
    return MOTION.history(limit)


@app.post("/api/motion/command")
async def motion_command(payload: MotionCommandRequest, request: Request):
    try:
        result = await asyncio.to_thread(_manual_motion, payload, _actor(request), _base_epoch())
    except MotionControlError as error:
        return _control_error(error)
    except ApproachError as error:
        return _control_error(error)
    except RuntimeError as error:
        return JSONResponse(status_code=409, content={
            "accepted": False,
            "error": {"code": "head_tracking_busy", "message": str(error)},
        })
    return _command_result(result)


@app.post("/api/motion/sequence")
async def motion_sequence(payload: MotionSequenceRequest, request: Request):
    steps = []
    for item in payload.steps:
        definition = MOTION.commands.get(item.action_id)
        if (not definition or definition.get("dashboard_enabled") is False
                or definition.get("confirmation") not in (None, "none")
                or item.action_id in ("motion_stop", "emergency_stop")):
            return JSONResponse(status_code=400, content={
                "accepted": False,
                "error": {"code": "action_not_available",
                          "message": f"Action is not available in a sequence: {item.action_id}"},
            })
        steps.append({
            "action_id": item.action_id,
            "reason": item.reason or payload.reason or "voice agent motion sequence",
            "duration_ms": (item.duration_ms or 3000)
            if definition.get("interaction") == "hold" else None,
        })
    try:
        with BASE_CONTROL_LOCK:
            control_epoch = _base_epoch()
            _check_base_gate(control_epoch)
            if MOTION.motion.is_busy():
                raise MotionControlError("A motion command is already in progress", 409, "motion_busy")
            result = SEQUENCES.start(
                steps, payload.reason, _actor(request), control_epoch,
                payload.client_request_id,
            )
    except (MotionControlError, ApproachError) as error:
        return _control_error(error)
    except RuntimeError as error:
        return JSONResponse(status_code=409, content={
            "accepted": False,
            "error": {"code": "sequence_busy", "message": str(error)},
        })
    return JSONResponse(status_code=202, content=result)


async def _base_stop(request, payload, emergency=False):
    global BASE_CONTROL_EPOCH, BASE_STOP_INFLIGHT
    # A short independent gate lets STOP invalidate queued work immediately,
    # without waiting for a slow native start or HeadOnly shutdown lock.
    with BASE_GATE_LOCK:
        BASE_CONTROL_EPOCH += 1
        BASE_STOP_INFLIGHT += 1
    SEQUENCES.cancel(payload.reason or ("operator emergency stop" if emergency else "operator stop"))
    cancellation = asyncio.create_task(asyncio.to_thread(APPROACH.cancel,
        payload.reason or ("operator emergency stop" if emergency else "operator stop")))
    try:
        if emergency:
            result = await asyncio.to_thread(MOTION.emergency_stop, payload.reason, _actor(request))
        else:
            result = await asyncio.to_thread(MOTION.stop, payload.reason, _actor(request), payload.client_request_id)
        try:
            result["person_approach"] = await cancellation
        except Exception:
            LOG.exception("Approach cancellation after stop was not confirmed")
        try:
            await asyncio.to_thread(HEAD_TRACKING.set_enabled, False)
        except Exception:
            LOG.exception("Head tracking stop was not confirmed")
        return _command_result(result)
    finally:
        with BASE_GATE_LOCK:
            BASE_STOP_INFLIGHT -= 1


@app.post("/api/motion/stop")
async def motion_stop(request: Request, payload: MotionSimpleRequest | None = None):
    return await _base_stop(request, payload or MotionSimpleRequest())


@app.post("/api/motion/emergency-stop")
async def motion_emergency_stop(request: Request, payload: MotionSimpleRequest | None = None):
    return await _base_stop(request, payload or MotionSimpleRequest(), emergency=True)


@app.post("/api/motion/emergency-reset")
async def motion_emergency_reset(request: Request, payload: MotionSimpleRequest | None = None):
    payload = payload or MotionSimpleRequest()
    result = await asyncio.to_thread(MOTION.reset_emergency, payload.reason, _actor(request))
    return _command_result(result)


@app.websocket("/ws/state")
async def websocket_state(websocket: WebSocket):
    global STATE_CLIENT_COUNT
    await websocket.accept()
    STATE_CLIENT_COUNT += 1
    # Wait for a snapshot built after this connection, rather than replaying
    # a cached payload from the previous connected client.
    version = STATE_BROADCAST_VERSION
    try:
        while True:
            version, payload = await _next_live_state(version)
            await websocket.send_text(payload)
    except (WebSocketDisconnect, RuntimeError):
        return
    finally:
        STATE_CLIENT_COUNT = max(0, STATE_CLIENT_COUNT - 1)


def logging_config():
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        },
        "handlers": {
            "rotating_file": {
                "class": "logging.handlers.RotatingFileHandler",
                "formatter": "default",
                "filename": str(ROOT / "logs" / "dashboard.log"),
                "maxBytes": 2 * 1024 * 1024,
                "backupCount": 3,
                "encoding": "utf-8",
            },
        },
        "root": {"level": "INFO", "handlers": ["rotating_file"]},
        "loggers": {
            "uvicorn": {"level": "INFO", "handlers": ["rotating_file"], "propagate": False},
            "uvicorn.error": {"level": "INFO", "handlers": ["rotating_file"], "propagate": False},
            "uvicorn.access": {"level": "INFO", "handlers": ["rotating_file"], "propagate": False},
        },
    }


if __name__ == "__main__":
    uvicorn.run(app, host=CONFIG["host"], port=CONFIG["port"],
                log_config=logging_config(), access_log=True)
