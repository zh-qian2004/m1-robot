"""Isolated microphone WebSocket service for reliable full-duplex barge-in."""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi import FastAPI  # noqa: E402

from api.audio_routes import create_audio_router  # noqa: E402
from api.speaker_routes import create_speaker_router  # noqa: E402
from audio_gateway import AudioGateway  # noqa: E402
from echo_suppression import EchoSuppressor  # noqa: E402
from processors.speaker_identity import SpeakerIdentityProcessor  # noqa: E402
from ros_runtime import RosRuntime  # noqa: E402
from shared_audio_window import LOOPBACK, SharedWindowReceiver  # noqa: E402
from speaker_identity import SpeakerIdentityService  # noqa: E402

CONFIG_PATH = Path(os.environ.get("AUDIO_SERVICE_CONFIG", str(ROOT / "config" / "service.json")))
with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
    CONFIG = json.load(handle)

SPEAKER_CONFIG_PATH = Path(
    os.environ.get("AUDIO_SPEAKER_CONFIG", str(ROOT / "config" / "speaker.json"))
)
if SPEAKER_CONFIG_PATH.exists():
    with open(SPEAKER_CONFIG_PATH, "r", encoding="utf-8") as handle:
        SPEAKER_CONFIG = json.load(handle)
else:
    SPEAKER_CONFIG = {"enabled": False}

SPEAKER_MODE = os.environ.get("AUDIO_INPUT_SPEAKER_MODE", "identity").strip().lower()
if SPEAKER_MODE == "auto":
    SPEAKER_MODE = "identity" if SPEAKER_CONFIG.get("provider") == "x5_bpu_campplus" else "timing_only"
if SPEAKER_MODE == "timing_only":
    SPEAKER_CONFIG = {**SPEAKER_CONFIG, "enabled": False, "timing_only": True}
elif SPEAKER_MODE != "identity":
    raise ValueError(f"unsupported AUDIO_INPUT_SPEAKER_MODE: {SPEAKER_MODE}")

log_dir = ROOT / "logs"
log_dir.mkdir(parents=True, exist_ok=True)
handler = logging.handlers.RotatingFileHandler(
    log_dir / "input_service.log",
    maxBytes=int(CONFIG.get("service", {}).get("log_max_bytes", 5 * 1024 * 1024)),
    backupCount=int(CONFIG.get("service", {}).get("log_backup_count", 3)),
    encoding="utf-8",
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.getLogger().setLevel(logging.INFO)
logging.getLogger().addHandler(handler)
LOG = logging.getLogger("audio_input_service")

runtime_config = dict(CONFIG.get("ros", {}))
runtime_config["executor_threads"] = 1
RUNTIME = RosRuntime(runtime_config, node_name="audio_service_input")
ECHO_SUPPRESSOR = EchoSuppressor(CONFIG.get("echo_suppression", {}))
GATEWAY = AudioGateway(CONFIG, runtime=RUNTIME, echo_suppressor=ECHO_SUPPRESSOR)
SPEAKERS = SpeakerIdentityService(
    SPEAKER_CONFIG,
    root=ROOT,
    acoustic_state_provider=ECHO_SUPPRESSOR.status,
)
GATEWAY.sessions.register(
    "speaker_identity", lambda: SpeakerIdentityProcessor(SPEAKERS)
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    speaker_session_id = None
    shared_window_transport = None
    speaker_capture_ready = await SPEAKERS.start()
    await GATEWAY.start()
    try:
        if SPEAKERS.ready and SPEAKER_CONFIG.get("provider") == "x5_bpu_campplus":
            localization_path = Path(os.environ.get(
                "AUDIO_LOCALIZATION_CONFIG", str(ROOT / "config/localization.json")
            ))
            try:
                if localization_path.is_file():
                    shared = json.loads(localization_path.read_text(encoding="utf-8")).get("shared_speaker_window", {})
                    if shared.get("enabled") is True:
                        shared_window_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                            lambda: SharedWindowReceiver(SPEAKERS.submit_shared_window),
                            local_addr=(LOOPBACK, int(shared["port"])),
                        )
                        SPEAKERS.shared_window_enabled = True
            except (OSError, ValueError, KeyError):
                LOG.exception("could not start the shared speaker window receiver")
        if speaker_capture_ready:
            session = await GATEWAY.sessions.start_session(
                "speaker_identity",
                pre_roll_ms=SPEAKERS.pre_roll_ms,
                policy="drop_oldest",
                capacity=250,
            )
            speaker_session_id = session["session_id"]
        yield
    finally:
        if shared_window_transport is not None:
            shared_window_transport.close()
            SPEAKERS.shared_window_enabled = False
        if speaker_session_id:
            try:
                await GATEWAY.sessions.stop_session(speaker_session_id)
            except Exception:
                LOG.exception("停止说话人 Processor 失败")
        await GATEWAY.stop()
        await SPEAKERS.stop()
        await asyncio.to_thread(RUNTIME.stop)


app = FastAPI(title="M1 audio input service", version=AudioGateway.VERSION, lifespan=lifespan)
app.include_router(create_audio_router(
    GATEWAY, CONFIG.get("input", {}), speaker_service=SPEAKERS
))
app.include_router(create_speaker_router(SPEAKERS))


@app.get("/api/health")
async def health():
    input_health = GATEWAY.health()
    return {
        "service": "audio_input_service",
        "status": "ok" if input_health.get("online") else "degraded",
        "version": AudioGateway.VERSION,
        "input": input_health,
        "speakers": SPEAKERS.status(),
        "ros_runtime": RUNTIME.status(),
    }


def run() -> None:
    import uvicorn

    port = int(os.environ.get("AUDIO_INPUT_SERVICE_PORT", "8093"))
    LOG.info("启动独立麦克风服务 http://127.0.0.1:%d", port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_config=None, access_log=False, lifespan="on")


if __name__ == "__main__":
    run()
