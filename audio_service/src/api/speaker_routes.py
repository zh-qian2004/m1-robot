"""Speaker enrollment, identity status and event stream routes."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field


class EnrollmentRequest(BaseModel):
    speaker_id: str
    display_name: str = ""
    role: str = "guest"


class ListeningTargetRequest(BaseModel):
    speaker_id: Optional[str] = Field(default=None, max_length=80)

    class Config:
        extra = "forbid"


class IdentityBindingRequest(BaseModel):
    claim_id: str = Field(..., min_length=1, max_length=200)
    display_name: str = Field(..., min_length=1, max_length=120)
    turn_id: str = Field(..., min_length=1, max_length=200)
    speaker_turn_ids: List[str]
    claim_text: str = Field(..., min_length=1, max_length=1600)

    class Config:
        extra = "forbid"


def create_speaker_router(service) -> APIRouter:
    router = APIRouter()

    def error(exc: Exception) -> HTTPException:
        if isinstance(exc, ValueError):
            return HTTPException(status_code=422, detail=str(exc))
        if isinstance(exc, RuntimeError):
            return HTTPException(status_code=409, detail=str(exc))
        return HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")

    @router.get("/api/speakers/status")
    async def speaker_status():
        return service.status()

    @router.get("/api/speakers")
    async def speaker_list():
        return {"items": service.list_profiles()}

    @router.get("/api/speakers/listening-target")
    async def listening_target():
        return service.listening_target()

    @router.put("/api/speakers/listening-target")
    async def set_listening_target(payload: ListeningTargetRequest):
        try:
            return service.set_listening_target(payload.speaker_id)
        except Exception as exc:
            raise error(exc) from exc

    @router.post("/api/speakers/identity/bind")
    async def identity_bind(payload: IdentityBindingRequest):
        try:
            return await service.bind_identity(
                claim_id=payload.claim_id, display_name=payload.display_name,
                turn_id=payload.turn_id, speaker_turn_ids=payload.speaker_turn_ids,
                claim_text=payload.claim_text,
            )
        except Exception as exc:
            raise error(exc) from exc

    @router.post("/api/speakers/enroll/start")
    async def enrollment_start(payload: EnrollmentRequest):
        try:
            return await service.begin_enrollment(
                payload.speaker_id, payload.display_name, payload.role
            )
        except Exception as exc:
            raise error(exc) from exc

    @router.post("/api/speakers/enroll/finish")
    async def enrollment_finish():
        try:
            return await service.finish_enrollment()
        except Exception as exc:
            raise error(exc) from exc

    @router.post("/api/speakers/enroll/cancel")
    async def enrollment_cancel():
        return service.cancel_enrollment()

    @router.delete("/api/speakers/{speaker_id}")
    async def speaker_delete(speaker_id: str):
        if not service.delete_profile(speaker_id):
            raise HTTPException(status_code=404, detail="speaker not found")
        return {"deleted": True, "speaker_id": speaker_id}

    @router.get("/api/speakers/learning/status")
    async def learning_status():
        return service.learning.status()

    @router.post("/api/speakers/{speaker_id}/learning/rollback")
    async def learning_rollback(speaker_id: str):
        try:
            return service.rollback_learning(speaker_id)
        except Exception as exc:
            raise error(exc) from exc

    @router.websocket("/ws/speakers/events")
    async def speaker_events(websocket: WebSocket):
        await websocket.accept()
        queue = service.subscribe()
        try:
            await websocket.send_json({"type": "speaker.status", **service.status(),
                                       "profiles": service.list_profiles()})
            while True:
                await websocket.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            service.unsubscribe(queue)

    return router

