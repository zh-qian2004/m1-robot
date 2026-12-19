import copy
import json
from pathlib import Path

import pytest

from speaker_learning import SpeakerLearning
from speaker_identity import SpeakerIdentityService
from m1_audio_test_fixtures import (
    FakeSpeakerProvider as FakeProvider,
    speaker_config as config,
    speaker_frame as frame,
)


def observation(**overrides):
    return dict(best_id=None, score=-1, margin=0, verified=False,
                audio_ms=2500, evidence_turns=1,
                quality={"snr_db": 25, "clip_ratio": 0, "playback_frames": 0},
                start_sequence=1, end_sequence=125, **overrides)


def learn(learner, profiles, vector=(1, 0, 0), **overrides):
    values = observation()
    values.update(overrides)
    return learner.observe(profiles, vector, **values)


def test_unknown_needs_multiple_consistent_utterances_and_creates_guest():
    learner = SpeakerLearning({"enabled": True})
    profiles = {}
    for i in range(5):
        event = learn(learner, profiles, start_sequence=i * 200 + 1, end_sequence=i * 200 + 125,
                      speaker_turn_id=f"segment-{i}")
        assert len(profiles) == (1 if i == 4 else 0)
    assert event["type"] == "speaker.auto_registered"
    assert event["evidence"] == [f"segment-{i}" for i in range(5)]
    profile = next(iter(profiles.values()))
    assert profile["role"] == "guest"
    assert profile["voiced_ms"] == 12500
    assert not learner.candidates
    # Subsequent uncertain matches must not produce another candidate.
    learn(learner, profiles, score=0.28)
    assert not learner.candidates


@pytest.mark.parametrize("overrides", [
    {"quality": {"snr_db": 25, "clip_ratio": 0, "playback_frames": 1, "near_end_frames": 1}},
    {"quality": {"snr_db": 5, "clip_ratio": 0, "playback_frames": 0}},
    {"quality": {"snr_db": 25, "clip_ratio": .1, "playback_frames": 0}},
    {"quality": {}}, {"audio_ms": 500}, {"evidence_turns": 2},
])
def test_bad_or_playback_audio_cannot_register_or_enhance(overrides):
    learner = SpeakerLearning({"enabled": True})
    profiles = {"owner": {"embedding": [1, 0, 0]}}
    before = copy.deepcopy(profiles)
    assert learn(learner, profiles, **overrides) is None
    assert learn(learner, profiles, best_id="owner", verified=True, score=.95, margin=.8, **overrides) is None
    assert profiles == before
    assert not learner.candidates


def test_candidates_do_not_merge_different_speakers_or_repeat_segments():
    learner = SpeakerLearning({"enabled": True})
    profiles = {}
    learn(learner, profiles)
    learn(learner, profiles)  # duplicate
    learn(learner, profiles, vector=(0, 1, 0), start_sequence=201, end_sequence=325)
    assert [len(v["samples"]) for v in learner.candidates.values()] == [1, 1]
    assert not profiles


def test_candidates_expire_and_are_bounded():
    learner = SpeakerLearning({"enabled": True, "max_candidates": 1, "candidate_ttl_seconds": 60})
    learn(learner, {}, now=1000)
    learn(learner, {}, vector=(0, 1, 0), now=1001)
    assert len(learner.candidates) == 1
    learn(learner, {}, now=1100)
    assert len(learner.candidates) == 1
    assert next(iter(learner.candidates.values()))["updated_at"] == 1100


@pytest.mark.parametrize("settings, cap", [({}, 12), ({"candidate_max_samples": 20}, 20)])
def test_candidate_sample_cap_preserves_legacy_configs_and_profile_limit(settings, cap):
    learner = SpeakerLearning({"enabled": True, "target_audio_ms": 100000, **settings})
    profiles = {}
    for i in range(21):
        assert learn(learner, profiles, start_sequence=i * 200 + 1, end_sequence=i * 200 + 125) is None
    candidate = next(iter(learner.candidates.values()))
    assert len(candidate["samples"]) == cap
    assert candidate["audio_ms"] == cap * 2500
    assert learner.config["max_samples"] == 12


@pytest.mark.asyncio
async def test_enhancement_persistence_and_rollback(tmp_path):
    cfg = config(tmp_path)
    cfg["learning"] = {"enabled": True}
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    await service.start()
    original = {"speaker_id": "owner", "display_name": "主人", "role": "owner",
                "embedding": [1., 0., 0.], "created_at": 1, "updated_at": 1}
    service.profiles["owner"] = copy.deepcopy(original)
    event = learn(service.learning, service.profiles, vector=(.9, .1, 0),
                  best_id="owner", score=.9, margin=.5, verified=True, now=1000)
    assert event["type"] == "speaker.enhanced"
    assert service.profiles["owner"]["embedding"] != original["embedding"]
    assert learn(service.learning, service.profiles, best_id="owner", score=.9,
                 margin=.5, verified=True, now=1001) is None
    service._save_profiles()
    service._load_profiles()
    public = json.dumps(service.list_profiles())
    assert "embedding" not in public and "learning_samples" not in public
    assert service.profiles["owner"]["revision"] == 2
    service.rollback_learning("owner")
    assert service.profiles["owner"]["embedding"] == original["embedding"]
    service._load_profiles()
    assert service.profiles["owner"]["embedding"] == original["embedding"]
    await service.stop()


def test_recognition_threshold_is_not_learning_threshold_and_drift_is_bounded():
    learner = SpeakerLearning({"enabled": True, "enhance_cooldown_seconds": 0})
    profiles = {"x": {"embedding": [1., 0., 0.]}}
    assert learn(learner, profiles, best_id="x", verified=True, score=.35, margin=.2) is None
    for i in range(200):
        learn(learner, profiles, vector=(.1, .995, 0), best_id="x",
              verified=True, score=.9, margin=.5, now=1000 + i)
    assert profiles["x"]["embedding"][0] >= .90
    assert len(profiles["x"]["learning_history"]) <= 5
    assert len(profiles["x"]["learning_samples"]) <= 12


@pytest.mark.asyncio
async def test_empty_registry_auto_registers_through_real_identification_pipeline(tmp_path):
    import asyncio
    cfg = config(tmp_path)
    cfg.update(start_frames=3, end_silence_ms=500, pre_roll_ms=300, min_audio_ms=500)
    cfg["learning"] = {"enabled": True, "target_audio_ms": 5000, "candidate_max_samples": 20}
    service = SpeakerIdentityService(cfg, provider=FakeProvider())
    await service.start()
    sequence = 0
    for i in range(5):
        for _ in range(50):
            sequence += 1
            await service.accept(frame(sequence))
        for _ in range(25):
            sequence += 1
            await service.accept(frame(sequence, 0))
        await asyncio.gather(*service._inference_tasks)
        assert len(service.profiles) == (1 if i == 4 else 0)
    assert len(service.profiles) == 1
    assert next(iter(service.profiles.values()))["voiced_ms"] == 5000
    assert any(e["type"] == "speaker.auto_registered" for e in service._events)
    assert not any(e.get("status") == "failed" for e in service._events)
    await service.stop()


def test_disabled_learning_and_ambiguous_matching_do_not_mutate_profiles():
    learner = SpeakerLearning({})
    profiles = {}
    assert learn(learner, profiles) is None
    assert not learner.candidates
    learner = SpeakerLearning({"enabled": True})
    learn(learner, profiles)
    learn(learner, profiles, vector=(0, 1, 0), start_sequence=201, end_sequence=325)
    learn(learner, profiles, vector=(.707, .707, 0), start_sequence=401, end_sequence=525)
    assert learner.counts["ambiguous_candidate"] == 1
    assert all(len(c["samples"]) == 1 for c in learner.candidates.values())


def test_speaker_segment_namespace_is_unique_across_service_restarts(tmp_path):
    first = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    second = SpeakerIdentityService(config(tmp_path), provider=FakeProvider())
    assert first._instance_id != second._instance_id
    first.executor.shutdown()
    second.executor.shutdown()


def production_learning():
    path = Path(__file__).parents[1] / "config" / "speaker.json"
    return json.loads(path.read_text(encoding="utf-8"))["learning"]


def test_candidate_centre_matches_across_voice_variation():
    learner = SpeakerLearning(production_learning())
    profiles = {}
    quality = {"snr_db": 10, "clip_ratio": 0, "playback_frames": 0}
    learn(learner, profiles, audio_ms=600, quality=quality)
    key = learner.last_candidate_id
    assert key
    learn(learner, profiles, (.6, .8, 0), start_sequence=201, end_sequence=325, audio_ms=1600)
    # Similarity to first sample is only .28, but .68 to the normalized centre.
    event = learn(learner, profiles, (.28, .96, 0), start_sequence=401, end_sequence=525,
                  audio_ms=1800)
    assert event["candidate_id"] == key and event["type"] == "speaker.auto_registered"
    assert profiles[event["speaker_id"]]["voiced_ms"] == 4000


@pytest.mark.asyncio
async def test_temporary_id_survives_restart_and_expires(tmp_path):
    import asyncio
    cfg = config(tmp_path)
    cfg.update(learning=production_learning(), end_silence_ms=500, min_audio_ms=500)
    for n in range(3):
        service = SpeakerIdentityService(cfg, provider=FakeProvider())
        assert await service.start()
        for i in range(1, 76):
            await service.accept(frame(i) if i <= 50 else frame(i, 0))
        await asyncio.gather(*service._inference_tasks)
        event = next(e for e in service._events if e["type"] == "speaker.identity")
        assert event["status"] == "unknown" and not event["speaker_id"]
        if n == 0:
            key = event["candidate_id"]
        assert event["candidate_id"] == key
        assert not service.profiles and len(service.learning.candidates[key]["samples"]) == n + 1
        await service.stop()
    service.learning.expire(service.learning.candidates[key]["updated_at"] + 86401)
    assert not service.learning.candidates
