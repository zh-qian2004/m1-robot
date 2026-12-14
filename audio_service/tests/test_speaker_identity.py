from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from input.audio_frame import AudioFormat, make_frame
from speaker_identity import SpeakerIdentityService


class FakeProvider:
    name = "fake"

    def load(self):
        return {"provider": self.name, "dimension": 3, "load_ms": 1.0}

    def embed(self, pcm, sample_rate=16000):
        assert pcm
        return [1.0, 0.0, 0.0]


class MustNotLoadProvider(FakeProvider):
    def load(self):
        raise AssertionError("timing-only mode must not load the embedding model")


@pytest.mark.asyncio
async def test_timing_only_mode_emits_capture_timeline_without_loading_model(tmp_path):
    cfg = config(tmp_path)
    cfg.update(enabled=False, timing_only=True)
    service = SpeakerIdentityService(cfg, provider=MustNotLoadProvider())
    assert await service.start()
    assert service.ready is False
    assert service.status()["mode"] == "timing_only"
    assert service.status()["capture_ready"] is True
    queue = service.subscribe()
    capture_base = time.monotonic_ns() - 40_000_000
    for sequence, amplitude in ((1, 2000), (2, 0)):
        await service.accept(make_frame(
            sequence=sequence,
            pcm=int(amplitude).to_bytes(2, "little", signed=True) * 320,
            fmt=AudioFormat(16000, 1, 2),
            captured_at_ns=capture_base + sequence * 20_000_000,
        ))
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    assert [event["type"] for event in events] == [
        "speaker.turn.started", "speaker.turn.ended", "speaker.identity"
    ]
    assert events[1]["audio_timing_available"] is True
    assert events[2]["status"] == "timing_only"
    assert service.status()["decisions"]["timing_only"] == 1
    with pytest.raises(RuntimeError, match="speaker model is not ready"):
        await service.begin_enrollment("owner", "Owner", "owner")
    await service.stop()


@pytest.mark.asyncio
async def test_turn_end_exposes_capture_interval_before_identity_inference(tmp_path):
    service = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    assert await service.start()
    queue = service.subscribe()
    capture_base = time.monotonic_ns() - 40_000_000
    for sequence, amplitude in ((1, 2000), (2, 0)):
        await service.accept(make_frame(
            sequence=sequence, pcm=int(amplitude).to_bytes(2, 'little', signed=True) * 320,
            fmt=AudioFormat(16000, 1, 2), captured_at_ns=capture_base + sequence * 20_000_000,
        ))
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    ended = next(event for event in events if event['type'] == 'speaker.turn.ended')
    assert ended['audio_timing_available'], json.dumps(ended, ensure_ascii=False, sort_keys=True)
    assert ended['sequence_end_inclusive']
    assert ended['audio_start_sequence'] == 1 and ended['audio_end_sequence'] == 2
    assert ended['audio_end_captured_mono'] <= time.monotonic()
    assert ended['audio_timing_source'] == 'monotonic_sample_clock_anchored_to_ros_arrival'
    assert ended['audio_upstream_latency_verified'] is False
    assert ended['audio_timing_uncertainty_ms'] is None
    identity = next(event for event in events if event['type'] == 'speaker.identity')
    assert events.index(ended) < events.index(identity)
    assert identity['audio_instance_id'] == ended['audio_instance_id']
    await service.stop()


def config(tmp_path: Path):
    return {
        "enabled": True,
        "registry_path": str(tmp_path / "speakers.json"),
        "sample_rate": 16000,
        "frame_ms": 20,
        "energy_threshold_dbfs": -60,
        "start_frames": 1,
        "end_silence_ms": 20,
        "pre_roll_ms": 20,
        "min_audio_ms": 1000,
        "enrollment_sample_ms": 1000,
        "enrollment_min_samples": 2,
        "enrollment_target_ms": 2000,
        "auto_finish_enrollment": False,
    }


def frame(sequence: int, value: int = 2000):
    pcm = int(value).to_bytes(2, "little", signed=True) * 320
    return make_frame(
        sequence=sequence,
        pcm=pcm,
        fmt=AudioFormat(16000, 1, 2),
        captured_at_ns=time.time_ns(),
    )


def test_listening_target_is_validated_persisted_and_published(tmp_path):
    cfg = config(tmp_path)
    cfg["listening_target_path"] = str(tmp_path / "listening-target.json")
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    service.profiles["owner"] = {
        "speaker_id": "owner", "display_name": "Owner", "embedding": [1.0, 0.0, 0.0]
    }
    queue = service.subscribe()

    with pytest.raises(ValueError, match="speaker not found"):
        service.set_listening_target("missing")
    result = service.set_listening_target("owner")
    assert result["enabled"] is True and result["speaker_id"] == "owner"
    assert queue.get_nowait()["type"] == "speaker.listening_target"

    restored = SpeakerIdentityService(cfg, provider=FakeProvider())
    restored.profiles = dict(service.profiles)
    restored._load_listening_target()
    assert restored.listening_target_id == "owner"
    assert restored.set_listening_target(None)["enabled"] is False


def test_localized_candidate_uses_one_target_threshold_without_margin_gate(tmp_path):
    cfg = config(tmp_path)
    cfg.update(threshold=.55, localized_candidate_threshold=.45)
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    service.profiles["owner"] = {"speaker_id": "owner", "embedding": [1., 0., 0.]}
    service.profiles["rival"] = {
        "speaker_id": "rival", "embedding": [.99, (1 - .99 ** 2) ** .5, 0.]
    }
    embedding = [.50, 3 ** .5 / 2, 0.]

    assert service._match_embedding(
        embedding, target_id="owner", require_margin=False
    )[-1] == "low_score"
    best, score, _margin, _threshold, reason = service._match_embedding(
        embedding,
        threshold_override=service.localized_candidate_threshold,
        target_id="owner",
        require_margin=False,
    )
    assert best["speaker_id"] == "owner" and score == pytest.approx(.5)
    assert reason is None


@pytest.mark.asyncio
async def test_enrollment_persists_profile_without_raw_audio(tmp_path):
    service = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    assert await service.start()
    await service.begin_enrollment("owner", "主人", "owner")
    for sequence in range(1, 105):
        await service.accept(frame(sequence))
    result = await service.finish_enrollment()
    assert result["speaker_id"] == "owner"
    assert service.list_profiles()[0]["role"] == "owner"
    payload = json.loads((tmp_path / "speakers.json").read_text("utf-8"))
    assert "pcm" not in json.dumps(payload)
    assert len(payload["items"][0]["embedding"]) == 3
    assert payload["items"][0]["sample_count"] == 2
    assert result["sample_count"] == 2
    await service.stop()


@pytest.mark.asyncio
async def test_identity_event_is_emitted_after_speech(tmp_path):
    service = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner",
        "display_name": "主人",
        "role": "owner",
        "embedding": [1.0, 0.0, 0.0],
        "created_at": 1.0,
        "updated_at": 1.0,
    }
    queue = service.subscribe()
    for sequence in range(1, 56):
        await service.accept(frame(sequence))
    await service.accept(frame(56, 0))
    events = []
    for _ in range(3):
        events.append(await asyncio.wait_for(queue.get(), timeout=1.0))
        if events[-1]["type"] == "speaker.identity":
            break
    identity = next(item for item in events if item["type"] == "speaker.identity")
    assert identity["status"] == "verified"
    assert identity["speaker_id"] == "owner"
    assert identity["inference_ms"] >= 0
    await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "min_audio_ms, extra_frames, wait_while_open, matching_profile, expect_provisional",
    [(500, 0, True, True, True), (1000, 0, True, True, True),
     (1000, 10, True, True, True), (1000, 0, False, True, False),
     (1000, 0, True, False, False)],
)
async def test_provisional_identity_preserves_final_decision(
    tmp_path, monkeypatch, min_audio_ms, extra_frames, wait_while_open, matching_profile, expect_provisional
):
    cfg = config(tmp_path)
    cfg.update(early_identification_enabled=True, min_audio_ms=min_audio_ms)
    provider = FakeProvider()
    provider.min_audio_ms = 500
    service = SpeakerIdentityService(cfg, provider=provider)
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner",
        "display_name": "Owner",
        "role": "owner",
        "embedding": [1.0, 0.0, 0.0] if matching_profile else [0.0, 1.0, 0.0],
    }
    learning_calls = []
    monkeypatch.setattr(service.learning, "observe", lambda *args, **kw: learning_calls.append(kw))
    queue = service.subscribe()
    min_frames = min_audio_ms // service.frame_ms
    for sequence in range(1, min_frames):
        await service.accept(frame(sequence))
    started = queue.get_nowait()
    assert started["type"] == "speaker.turn.started"
    assert not service._inference_tasks
    await service.accept(frame(min_frames))
    assert len(service._inference_tasks) == 1

    if wait_while_open:
        await asyncio.wait_for(asyncio.gather(*service._inference_tasks), timeout=1)
    if expect_provisional:
        early = queue.get_nowait()
        assert early["type"] == "speaker.identity.provisional"
        assert early["status"] == "candidate"
        assert early["speaker_turn_id"] == started["speaker_turn_id"]
        assert early["speaker_id"] == "owner"
        assert (early["audio_start_sequence"], early["audio_end_sequence"]) == (1, min_frames)
        assert early["audio_ms"] == min_audio_ms
    assert queue.empty()
    assert not learning_calls
    assert "identity" not in service._binding_turns[started["speaker_turn_id"]]
    end_sequence = min_frames + 1 + extra_frames
    for sequence in range(min_frames + 1, end_sequence):
        await service.accept(frame(sequence))
    await service.accept(frame(end_sequence, 0))
    assert queue.get_nowait()["type"] == "speaker.turn.ended"
    final = await asyncio.wait_for(queue.get(), timeout=1)
    assert final["type"] == "speaker.identity"
    assert final["speaker_turn_id"] == started["speaker_turn_id"]
    assert final["status"] == ("verified" if matching_profile else "unknown")
    assert final["audio_ms"] == min_audio_ms + service.frame_ms * extra_frames
    assert final["final_after_last_voice_ms"] >= 0
    assert final.get("embedding_reused", False) == (extra_frames == 0)
    assert service.status()["latency"]["inference_count"] == (2 if extra_frames else 1)
    assert len(learning_calls) == 1
    assert queue.empty()
    await service.stop()


@pytest.mark.asyncio
async def test_benchmark_reports_realtime_factor(tmp_path):
    service = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    assert await service.start()
    result = await service.benchmark(frame(1).pcm * 50, iterations=3)
    assert result["iterations"] == 3
    assert result["audio_ms"] == 1000
    assert result["realtime_factor_mean"] >= 0
    await service.stop()


@pytest.mark.asyncio
async def test_short_segments_are_never_concatenated_across_speaking_turns(tmp_path):
    cfg = config(tmp_path)
    cfg["evidence_target_ms"] = 1000
    cfg["early_identification_enabled"] = True
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner",
        "display_name": "主人",
        "role": "owner",
        "embedding": [1.0, 0.0, 0.0],
        "created_at": 1.0,
        "updated_at": 1.0,
    }
    queue = service.subscribe()
    sequence = 0
    for _turn in range(2):
        for _ in range(25):
            sequence += 1
            await service.accept(frame(sequence))
        sequence += 1
        await service.accept(frame(sequence, 0))

    identities = []
    for _ in range(6):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event["type"] != "speaker.identity.provisional"
        if event["type"] == "speaker.identity":
            identities.append(event)
        if len(identities) == 2:
            break
    assert identities[0]["status"] == "insufficient_audio"
    assert identities[0]["reason"] == "too_short"
    assert identities[1]["status"] == "insufficient_audio"
    assert all(item["evidence_turns"] == 1 for item in identities)
    assert service.status()["decisions"]["too_short"] == 2
    assert service.status()["evidence"]["cross_turn_aggregation_enabled"] is False
    await service.stop()


@pytest.mark.asyncio
async def test_vad_keeps_every_trigger_frame_and_reports_true_voiced_bounds(tmp_path):
    cfg = config(tmp_path)
    cfg.update(start_frames=3, pre_roll_ms=60, end_silence_ms=20)
    cfg["learning"] = {"enabled": True}
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    queue = service.subscribe()

    for sequence in range(1, 4):
        await service.accept(frame(sequence))
    await service.accept(frame(4, 0))

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    ended = next(item for item in events if item["type"] == "speaker.turn.ended")
    identity = next(item for item in events if item["type"] == "speaker.identity")
    assert ended["audio_ms"] == 60
    assert ended["voiced_start_sequence"] == 1
    assert ended["voiced_end_sequence"] == 3
    assert identity["status"] == "insufficient_audio"
    assert identity["evidence_audio_ms"] == 60
    await service.stop()


@pytest.mark.asyncio
async def test_enrollment_auto_finishes_with_multiple_samples(tmp_path):
    cfg = config(tmp_path)
    cfg["auto_finish_enrollment"] = True
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    queue = service.subscribe()
    await service.begin_enrollment("owner", "主人", "owner")
    for sequence in range(1, 105):
        await service.accept(frame(sequence))
    enrolled = None
    for _ in range(5):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        if event["type"] == "speaker.enrolled":
            enrolled = event
            break
    assert enrolled is not None
    assert enrolled["sample_count"] == 2
    assert service.enrollment is None
    assert service.list_profiles()[0]["sample_count"] == 2
    await service.stop()


@pytest.mark.asyncio
async def test_playback_dominated_segment_is_not_identified(tmp_path):
    state = {"value": "idle"}
    service = SpeakerIdentityService(
        config(tmp_path),
        provider=FakeProvider(),
        acoustic_state_provider=lambda: {"last": {"state": state["value"]}},
    )
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner", "display_name": "主人", "role": "owner",
        "embedding": [1.0, 0.0, 0.0], "created_at": 1.0, "updated_at": 1.0,
    }
    queue = service.subscribe()
    await service.accept(frame(1))
    state["value"] = "suppressed"
    await service.accept(frame(2))
    identity = None
    for _ in range(3):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        if event["type"] == "speaker.identity":
            identity = event
            break
    assert identity is not None
    assert identity["status"] == "unknown"
    assert identity["reason"] == "playback_active"
    assert service.status()["decisions"]["playback_active"] == 1
    await service.stop()


@pytest.mark.asyncio
async def test_near_end_window_identifies_target_while_playback_is_active(tmp_path):
    cfg = config(tmp_path)
    cfg.update(near_end_window_enabled=True, near_end_window_hop_ms=256)
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner", "display_name": "Owner", "role": "owner",
        "embedding": [1.0, 0.0, 0.0], "created_at": 1.0, "updated_at": 1.0,
    }
    service._listening_target_id = "owner"
    queue = service.subscribe()
    capture_base = time.monotonic_ns() - 520_000_000

    for sequence in range(1, 27):
        await service.accept(make_frame(
            sequence=sequence,
            pcm=(2000).to_bytes(2, "little", signed=True) * 320,
            fmt=AudioFormat(16000, 1, 2),
            captured_at_ns=capture_base + sequence * 20_000_000,
            acoustic_state="near_end",
        ))

    candidate = None
    for _ in range(5):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        if event["type"] == "speaker.identity.localized_candidate":
            candidate = event
            break
    assert candidate is not None
    assert candidate["status"] == "candidate"
    assert candidate["speaker_id"] == "owner"
    assert candidate["audio_ms"] == 512
    assert candidate["audio_timing_source"] == "echo_suppressed_near_end"
    assert candidate["azimuth_deg"] is None
    assert service.status()["shared_window"]["near_end_windows_submitted"] == 1
    await service.stop()


@pytest.mark.asyncio
async def test_playback_echo_does_not_create_a_near_end_speaker_window(tmp_path):
    cfg = config(tmp_path)
    cfg["near_end_window_enabled"] = True
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner", "display_name": "Owner",
        "embedding": [1.0, 0.0, 0.0],
    }
    service._listening_target_id = "owner"
    capture_base = time.monotonic_ns() - 520_000_000

    for sequence in range(1, 27):
        await service.accept(make_frame(
            sequence=sequence,
            pcm=(2000).to_bytes(2, "little", signed=True) * 320,
            fmt=AudioFormat(16000, 1, 2),
            captured_at_ns=capture_base + sequence * 20_000_000,
            acoustic_state="suppressed",
        ))

    await asyncio.sleep(0)
    assert service.status()["shared_window"]["near_end_windows_submitted"] == 0
    assert service.status()["shared_window"]["last_result"] is None
    await service.stop()


@pytest.mark.asyncio
async def test_adaptive_energy_gate_accepts_quiet_voice_above_noise_floor(tmp_path):
    cfg = config(tmp_path)
    cfg.update({
        "energy_threshold_dbfs": -42.0,
        "adaptive_energy_enabled": True,
        "energy_floor_dbfs": -55.0,
        "energy_ceiling_dbfs": -35.0,
        "vad_snr_db": 6.0,
    })
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    assert await service.start()
    service.profiles["owner"] = {
        "speaker_id": "owner", "display_name": "主人", "role": "owner",
        "embedding": [1.0, 0.0, 0.0], "created_at": 1.0, "updated_at": 1.0,
    }
    assert service.status()["thresholds"]["current_energy_dbfs"] == -49.0
    queue = service.subscribe()
    for sequence in range(1, 56):
        await service.accept(frame(sequence, 150))
    await service.accept(frame(56, 0))
    identity = None
    for _ in range(3):
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        if event["type"] == "speaker.identity":
            identity = event
            break
    assert identity is not None
    assert identity["status"] == "verified"
    await service.stop()
