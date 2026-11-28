"""Robot-local raw three-microphone localization API (loopback port 8095)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel, Field

from localization.service import LocalizationError, LocalizationService
from localization.recording import RecordingError


class CalibrationStart(BaseModel):
    label: str
    azimuth_deg: float
    duration_seconds: float = 4


class RecordingStart(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    duration_seconds: float = Field(ge=1 / 16000, le=12)


def create_app(service):
    @asynccontextmanager
    async def lifespan(_app):
        service.start()
        try:
            yield
        finally:
            await asyncio.to_thread(service.stop)

    app = FastAPI(title="M1 sound localization", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(LocalizationError)
    async def failure(_request, error):
        return JSONResponse(status_code=error.status_code, content={
            "error": {"code": error.code, "message": str(error)},
        })

    @app.exception_handler(RecordingError)
    async def recording_failure(_request, error):
        return JSONResponse(status_code=error.status_code, content={
            "error": {"code": error.code, "message": str(error)},
        })

    @app.post("/api/audio/localization/recording/start")
    async def recording_start(payload: RecordingStart):
        return await asyncio.to_thread(service.start_recording, payload.label, payload.duration_seconds)

    @app.get("/api/audio/localization/recording/{identifier}")
    async def recording_status(identifier: str):
        return service.recorder.get(identifier)

    @app.get("/api/audio/localization/recording/{identifier}/audio")
    async def recording_audio(identifier: str):
        return FileResponse(service.recorder.audio_path(identifier), media_type="audio/wav",
                            filename=identifier + ".wav")

    @app.get("/api/health")
    async def health():
        status = service.snapshot()
        return {"status": status.get("status", "ok" if status["online"] else "degraded"),
                "service": "sound_localization", "online": status["online"],
                "calibrated": status["calibration"]["calibrated"],
                "last_error": status.get("configuration_error") or status["last_error"]}

    @app.get("/api/audio/localization")
    async def localization():
        return service.snapshot()

    @app.get("/api/audio/localization/calibration")
    async def calibration():
        return service.calibration_status()

    @app.post("/api/audio/localization/calibration/start")
    async def start(payload: CalibrationStart):
        return service.start_calibration(payload.label, payload.azimuth_deg, payload.duration_seconds)

    @app.post("/api/audio/localization/calibration/commit")
    async def commit():
        return await asyncio.to_thread(service.commit_calibration)

    @app.post("/api/audio/localization/geometry/commit")
    async def commit_geometry(payload: dict):
        return await asyncio.to_thread(service.commit_geometry, payload)

    @app.post("/api/audio/localization/fingerprint/commit")
    async def commit_fingerprint(payload: dict):
        return await asyncio.to_thread(service.commit_fingerprint, payload)

    @app.post("/api/audio/localization/calibration/reset")
    async def reset():
        return service.reset_calibration()

    @app.websocket("/ws/audio/localization")
    async def stream(websocket: WebSocket):
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(service.snapshot())
                await asyncio.sleep(0.2)
        except (WebSocketDisconnect, RuntimeError):
            return

    return app


def run():
    import uvicorn
    root = Path(__file__).resolve().parent.parent
    path = Path(os.environ.get("AUDIO_LOCALIZATION_CONFIG", root / "config" / "localization.json"))
    config = json.loads(path.read_text(encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    service = LocalizationService(config, root)
    uvicorn.run(create_app(service), host="127.0.0.1", port=8095,
                access_log=False, log_config=None, lifespan="on")


if __name__ == "__main__":
    run()
