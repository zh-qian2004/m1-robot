"""Identity claims bind only to server-observed audio; no real microphone/model."""
from __future__ import annotations

import asyncio
import copy
import json
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.speaker_routes import create_speaker_router
from speaker_identity import SpeakerIdentityService
from m1_audio_test_fixtures import FakeSpeakerProvider as FakeProvider, speaker_config as config


def profile(speaker_id="guest-one", **overrides):
    return {"speaker_id": speaker_id, "display_name": speaker_id, "source": "automatic",
            "role": "guest", "embedding": [1.0, 0.0, 0.0],
            "anchor_embedding": [1.0, 0.0, 0.0], "learning_samples": [[1.0, 0.0, 0.0]],
            "created_at": 1.0, "updated_at": 1.0, "revision": 1, **overrides}


def identity(turn="speaker-one", speaker_id="guest-one", **overrides):
    return {"type": "speaker.identity", "speaker_turn_id": turn,
            "status": "verified" if speaker_id else "unknown", "speaker_id": speaker_id,
            "reason": None if speaker_id else "low_score",
            "confidence": 0.9 if speaker_id else -1.0, "margin": 1.9 if speaker_id else 0.0,
            "threshold": 0.3, "audio_ms": 3000, "evidence_audio_ms": 3000, "evidence_turns": 1,
            "quality": {"snr_db": 35.0, "clip_ratio": 0.0, "playback_frames": 0,
                        "near_end_frames": 0}, **overrides}


def request(*anchors, **overrides):
    return {"claim_id": "claim-one", "display_name": "小明", "turn_id": "gateway-one",
            "speaker_turn_ids": list(anchors or ["speaker-one"]),
            "claim_text": "我叫小明", **overrides}


async def make_service(tmp_path, **cfg_overrides):
    cfg = config(tmp_path)
    cfg["threshold"] = 0.3
    cfg.update(cfg_overrides)
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    return service


@pytest.mark.asyncio
async def test_verified_anonymous_profile_binds_and_preserves_template_role(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile(role="operator")
    before = copy.deepcopy(service.profiles["guest-one"])
    await service._publish(identity())
    result = await service.bind_identity(**request())
    assert result == {"claim_id": "claim-one", "status": "bound", "speaker_id": "guest-one",
                      "display_name": "小明"}
    saved = service.profiles["guest-one"]
    for field in ("speaker_id", "role", "embedding", "anchor_embedding", "learning_samples", "created_at", "revision"):
        assert saved[field] == before[field]
    assert saved["identity_binding"]["source"] == "self_report"
    assert saved["identity_binding"]["claim_text"] == "我叫小明"
    assert service._events[-1]["type"] == "speaker.identity_bound"
    assert json.loads(service.registry_path.read_text(encoding="utf-8"))["items"][0]["display_name"] == "小明"
    await service.stop()


@pytest.mark.asyncio
async def test_recent_audio_anchor_required_and_cannot_guess_profile(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    assert (await service.bind_identity(**request()))["status"] == "unavailable"
    assert service.profiles["guest-one"]["display_name"] == "guest-one"
    await service.stop()


@pytest.mark.asyncio
async def test_multiple_resolved_segments_need_one_identity_not_one_name(tmp_path):
    service = await make_service(tmp_path)
    service.profiles = {"guest-one": profile(), "guest-two": profile("guest-two")}
    await service._publish(identity("s1"))
    await service._publish(identity("s2", "guest-two"))
    assert (await service.bind_identity(**request("s1", "s2")))["status"] == "conflict"
    await service._publish(identity("s3"))
    assert (await service.bind_identity(**request("s1", "s3", claim_id="same-person")))["status"] == "bound"
    await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"status": "insufficient_audio"},
    {"status": "failed"},
    {"evidence_turns": 2},
    {"evidence_audio_ms": 500},
    {"quality": {"snr_db": 2, "clip_ratio": 0, "playback_frames": 0}},
    {"quality": {"snr_db": 35, "clip_ratio": 0.5, "playback_frames": 0}},
    {"quality": {"snr_db": 35, "clip_ratio": 0, "playback_frames": 5, "near_end_frames": 5}},
    {"quality": {}},
    {"margin": 0.01},
])
async def test_unreliable_verified_segment_never_binds_or_stays_pending(tmp_path, change):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    await service._publish(identity(**change))
    result = await service.bind_identity(**request())
    assert result["status"] == "unavailable"
    assert service.profiles["guest-one"]["display_name"] == "guest-one"
    assert service.status()["identity_binding"]["pending"] == 0
    await service.stop()


@pytest.mark.asyncio
async def test_unknown_single_segment_waits_for_its_own_registration_evidence(tmp_path):
    service = await make_service(tmp_path)
    await service._publish(identity(speaker_id=None))
    result = await service.bind_identity(**request())
    assert result["status"] == "pending"
    service.profiles["guest-other"] = profile("guest-other")
    await service._publish({"type": "speaker.auto_registered", "speaker_id": "guest-other", "evidence": ["unrelated"]})
    assert (await service.bind_identity(**request()))["status"] == "pending"
    service.profiles["guest-one"] = profile()
    await service._publish({"type": "speaker.auto_registered", "speaker_id": "guest-one", "evidence": ["speaker-one"]})
    assert (await service.bind_identity(**request()))["status"] == "bound"
    assert service.profiles["guest-other"]["display_name"] == "guest-other"
    await service.stop()


@pytest.mark.asyncio
async def test_pending_start_is_rejected_when_final_audio_is_bad(tmp_path):
    service = await make_service(tmp_path)
    await service._publish({"type": "speaker.turn.started", "speaker_turn_id": "speaker-one"})
    assert (await service.bind_identity(**request()))["status"] == "pending"
    await service._publish(identity(speaker_id=None, evidence_audio_ms=780))
    result = await service.bind_identity(**request())
    assert result["status"] == "unavailable" and result["reason"] == "insufficient_audio"
    service.profiles["guest-one"] = profile()
    await service._publish({"type": "speaker.auto_registered", "speaker_id": "guest-one", "evidence": ["speaker-one"]})
    assert service.profiles["guest-one"]["display_name"] == "guest-one"
    await service.stop()


@pytest.mark.asyncio
async def test_unknown_cannot_bind_from_multiple_segments_or_borderline_match(tmp_path):
    service = await make_service(tmp_path)
    await service._publish(identity("s1", speaker_id=None))
    await service._publish(identity("s2", speaker_id=None))
    assert (await service.bind_identity(**request("s1", "s2")))["status"] == "unavailable"
    await service._publish(identity("s3", speaker_id=None, reason="low_margin"))
    assert (await service.bind_identity(**request("s3", claim_id="ambiguous")))["status"] == "unavailable"
    await service._publish(identity("s4", speaker_id=None, confidence=0.28))
    assert (await service.bind_identity(**request("s4", claim_id="borderline")))["status"] == "unavailable"
    await service.stop()


@pytest.mark.asyncio
async def test_started_anchor_can_settle_verified_and_complete_binding(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    await service._publish({"type": "speaker.turn.started", "speaker_turn_id": "speaker-one"})
    assert (await service.bind_identity(**request()))["status"] == "pending"
    await service._publish(identity())
    assert (await service.bind_identity(**request()))["status"] == "bound"
    await service.stop()


@pytest.mark.asyncio
async def test_pending_expiration_is_not_reactivated_by_late_registration(tmp_path):
    service = await make_service(tmp_path)
    now = [100.0]
    service._binding_now = lambda: now[0]
    await service._publish(identity(speaker_id=None))
    assert (await service.bind_identity(**request()))["status"] == "pending"
    now[0] += 121
    service.profiles["guest-one"] = profile()
    await service._publish({"type": "speaker.auto_registered", "speaker_id": "guest-one", "evidence": ["speaker-one"]})
    result = await service.bind_identity(**request())
    assert result["status"] == "unavailable" and result["reason"] == "binding_expired"
    assert service.profiles["guest-one"]["display_name"] == "guest-one"
    await service.stop()


@pytest.mark.asyncio
async def test_claim_capacity_is_bounded_without_rebinding_somebody_else(tmp_path):
    service = await make_service(tmp_path)
    service.IDENTITY_BINDING_MAX_CLAIMS = 2
    await service._publish(identity(speaker_id=None))
    assert (await service.bind_identity(**request(claim_id="a")))["status"] == "pending"
    assert (await service.bind_identity(**request(claim_id="b")))["status"] == "pending"
    result = await service.bind_identity(**request(claim_id="c"))
    assert result["status"] == "unavailable" and result["reason"] == "binding_capacity_reached"
    assert len(service._binding_claims) == 2
    await service.stop()


@pytest.mark.asyncio
async def test_idempotence_conflict_and_reload(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    await service._publish(identity())
    first = await service.bind_identity(**request())
    before = service.registry_path.read_bytes()
    assert await service.bind_identity(**request()) == first
    assert service.registry_path.read_bytes() == before
    conflict = await service.bind_identity(**request(display_name="小红"))
    assert conflict["status"] == "conflict" and conflict["reason"] == "claim_id_reused"
    await service.stop()
    restored = await make_service(tmp_path)
    assert await restored.bind_identity(**request()) == first
    assert (await restored.bind_identity(**request(display_name="小红")))["status"] == "conflict"
    assert restored.profiles["guest-one"]["display_name"] == "小明"
    await restored.stop()


@pytest.mark.asyncio
async def test_an_existing_human_name_is_not_overwritten_or_profiles_merged(tmp_path):
    service = await make_service(tmp_path)
    service.profiles = {"guest-one": profile(source="manual", display_name="原姓名"),
                        "another": profile("another", source="manual", display_name="小明")}
    await service._publish(identity())
    assert (await service.bind_identity(**request()))["status"] == "conflict"
    assert service.profiles["guest-one"]["display_name"] == "原姓名"
    same = await service.bind_identity(**request(claim_id="same-name", display_name="原姓名"))
    assert same["status"] == "bound" and same["speaker_id"] == "guest-one"
    assert len(service.profiles) == 2
    await service.stop()


@pytest.mark.asyncio
async def test_automatic_origin_does_not_make_an_existing_human_name_anonymous(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile(source="automatic", display_name="原姓名")
    before = copy.deepcopy(service.profiles)
    await service._publish(identity())
    result = await service.bind_identity(**request())
    assert result["status"] == "conflict" and result["reason"] == "profile_already_named"
    assert service.profiles == before
    same = await service.bind_identity(**request(claim_id="same-existing-name", display_name="原姓名"))
    assert same["status"] == "bound"
    await service.stop()


@pytest.mark.asyncio
async def test_a_previously_bound_id_shaped_name_is_not_anonymous(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile(identity_binding={
        "claim_id": "prior-claim", "display_name": "guest-one", "source": "self_report"})
    before = copy.deepcopy(service.profiles)
    await service._publish(identity())
    result = await service.bind_identity(**request())
    assert result["status"] == "conflict" and result["reason"] == "profile_already_named"
    assert service.profiles == before
    same = await service.bind_identity(**request(claim_id="same-id-name", display_name="guest-one"))
    assert same["status"] == "bound"
    await service.stop()


@pytest.mark.asyncio
async def test_bind_does_not_merge_a_second_anonymous_profile_with_same_name(tmp_path):
    service = await make_service(tmp_path)
    service.profiles = {"guest-one": profile(), "another": profile("another", source="manual", display_name="小明")}
    await service._publish(identity())
    result = await service.bind_identity(**request())
    assert result["speaker_id"] == "guest-one"
    assert len(service.profiles) == 2
    await service.stop()


@pytest.mark.asyncio
async def test_persistence_failure_restores_full_profile_and_does_not_break_events(tmp_path, monkeypatch):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    original = copy.deepcopy(service.profiles)
    await service._publish({"type": "speaker.turn.started", "speaker_turn_id": "speaker-one"})
    assert (await service.bind_identity(**request()))["status"] == "pending"
    monkeypatch.setattr(service, "_save_profiles", lambda: (_ for _ in ()).throw(OSError("read only")))
    await service._publish(identity())
    assert (await service.bind_identity(**request()))["status"] == "unavailable"
    assert service.profiles == original
    assert service._events[-1]["type"] == "speaker.identity_binding_rejected"
    await service.stop()


@pytest.mark.asyncio
async def test_real_identification_learning_pipeline_completes_pending_registration(tmp_path):
    service = await make_service(tmp_path, learning={"enabled": True})
    for index in range(5):
        turn = f"real-{index}"
        await service._complete_segment(pcm=b"\x10\x00" * 48000, turn_id=turn,
            started_at=time.monotonic(), start_sequence=index * 250,
            end_sequence=index * 250 + 150, audio_ms=3000, voiced_dbfs=[-20.0] * 150,
            playback_frames=0, near_end_frames=0, segment_ms=3000)
        while service._inference_tasks:
            await asyncio.gather(*list(service._inference_tasks))
        if index in (0, 3):
            assert (await service.bind_identity(**request("real-0")))["status"] == "pending"
    assert (await service.bind_identity(**request("real-0")))["status"] == "bound"
    assert len(service.profiles) == 1
    assert next(iter(service.profiles.values()))["display_name"] == "小明"
    assert [e["type"] for e in service._events].count("speaker.auto_registered") == 1
    await service.stop()


@pytest.mark.asyncio
async def test_api_bounds_and_forbids_arbitrary_profile_or_role(tmp_path):
    service = await make_service(tmp_path)
    service.profiles["guest-one"] = profile()
    await service._publish(identity())
    app = FastAPI()
    app.include_router(create_speaker_router(service))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        result = await client.post("/api/speakers/identity/bind", json=request())
        assert result.status_code == 200 and result.json()["status"] == "bound"
        for invalid in (request(speaker_turn_ids=[]), request(speaker_turn_ids=["a"] * 17),
                        request(display_name="x" * 121), request(speaker_turn_ids=["x" * 121]),
                        request(role="owner"), request(speaker_id="guest-one")):
            assert (await client.post("/api/speakers/identity/bind", json=invalid)).status_code == 422
        items = (await client.get("/api/speakers")).json()["items"]
        assert items[0]["display_name"] == "小明" and "embedding" not in items[0]
    await service.stop()


def test_websocket_initial_status_includes_profile_names_without_embeddings(tmp_path):
    service = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    service.profiles["guest-one"] = profile(display_name="小明")
    app = FastAPI()
    app.include_router(create_speaker_router(service))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/speakers/events") as websocket:
            initial = websocket.receive_json()
            assert initial["profiles"][0]["display_name"] == "小明"
            assert "embedding" not in initial["profiles"][0]
    service.executor.shutdown(wait=False)
