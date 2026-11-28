"""Offline v3 replay checks using synthetic PCM and the production DSP."""
import copy
import importlib.util
import json
from pathlib import Path
import wave

import numpy as np
import pytest

try:
    from test_localization_fingerprint import model as fingerprint_model
except ModuleNotFoundError:
    from audio_service.tests.test_localization_fingerprint import model as fingerprint_model

SPEC = importlib.util.spec_from_file_location(
    "m1_test_v3_evaluation", Path(__file__).resolve().parents[1] / "scripts" /
    "evaluate-localization-verification.py")
EVALUATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(EVALUATE)
from localization.noise_profile import build_profile_from_wav, save_profile


def write_wav(path, seed, amplitude=10):
    data = np.random.default_rng(seed).normal(0, amplitude, (16 * 1024, 6)).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(6)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(data.tobytes())


class Bundle:
    def __init__(self, root):
        self.root = root
        write_wav(root / "profile-source.wav", 1)
        self.profile = build_profile_from_wav(root / "profile-source.wav")
        self.profile_path = root / "profile.npz"
        save_profile(self.profile, self.profile_path)
        self.fingerprint = fingerprint_model()
        self.fingerprint_path = root / "localization-steering-fingerprint.json"
        self.fingerprint_path.write_text(json.dumps(self.fingerprint, indent=2) + "\n", encoding="utf-8")
        self.model_path = root / "localization-calibration.json"
        self.model = {"schema": "m1-localization-calibration/v3", "mode": "empirical_cross_spectrum",
                      "fingerprint_file": "data/localization-steering-fingerprint.json",
                      "fingerprint_sha256": EVALUATE.file_sha256(self.fingerprint_path),
                      "angles_deg": self.fingerprint["angles_deg"], "resolution_deg": 45.,
                      "noise_profile_id": self.profile["profile_id"],
                      "processing_version": "noise-profile-srp-v1:chunks=5:interp=16"}
        self.identity = {"noise_profile_id": self.profile["profile_id"],
                         "processing_version": self.model["processing_version"],
                         "fingerprint_sha256": self.model["fingerprint_sha256"],
                         "estimator_version": "cross-spectrum-fingerprint-v2:chunks=12:step=1:interp=16",
                         "runtime_policy": {"temporal_policy": "fresh_consecutive_v1",
                                            "temporal_confirmation_frames": 3,
                                            "recent_observation_max_age_ms": 3000., "stale_after_ms": 500.}}
        write_wav(root / "positive.wav", 2, amplitude=300)
        write_wav(root / "negative.wav", 3)
        self.dataset = {"schema": "m1-localization-independent-verification/v1", "completed": True,
                        "dataset_role": "verification_only", "training_allowed": False,
                        "sample_rate": 16000, "channels": 6, "channel_indices": [0, 2, 3],
                        "source_position_reference": "phone_body_center_approximation",
                        "source_extent_measured": False,
                        "fixed_version": {"identity": self.identity},
                        "recordings": [
                            {"wav_path": "positive.wav", "included": True, "kind": "positive",
                             "sha256": EVALUATE.file_sha256(root / "positive.wav"),
                             "expected_azimuth_deg": 15., "distance_m": 1., "source_height_m": 1.5},
                            {"wav_path": "negative.wav", "included": True, "kind": "negative",
                             "sha256": EVALUATE.file_sha256(root / "negative.wav"), "condition": "ambient"}]}
        self.save()

    def save(self):
        self.identity["model_sha256"] = EVALUATE.canonical_sha256(self.model)
        self.model_path.write_text(json.dumps(self.model), encoding="utf-8")
        (self.root / "verification-dataset.json").write_text(json.dumps(self.dataset), encoding="utf-8")

    def evaluate(self, **kwargs):
        return EVALUATE.evaluate(self.root, self.model_path, self.profile_path, **kwargs)


@pytest.fixture
def bundle(tmp_path):
    return Bundle(tmp_path)


def test_v3_replays_production_dsp_and_retains_approximate_ground_truth(bundle, monkeypatch):
    observed = []
    production = EVALUATE.Localizer

    def capture(config):
        engine = production(config)
        observed.append(engine)
        return engine

    monkeypatch.setattr(EVALUATE, "Localizer", capture)
    result = bundle.evaluate()
    assert result["metrics"]["positive_trials"] == result["metrics"]["negative_trials"] == 1
    assert result["source_position_reference"] == "phone_body_center_approximation"
    assert result["source_extent_measured"] is False
    assert result["project_acceptance_completed"] is False
    assert len(observed) == 2
    for engine in observed:
        assert engine._mode == "fingerprint"
        assert engine.estimator_version == bundle.identity["estimator_version"]
        assert engine.temporal_confirmation_frames == 3
        assert engine._fingerprint.output_resolution_deg == 1


def test_v3_explicit_sidecar_location_is_supported(bundle):
    elsewhere = bundle.root / "frozen-fingerprint.json"
    bundle.fingerprint_path.replace(elsewhere)
    with pytest.raises(ValueError, match="missing or oversized"):
        bundle.evaluate()
    assert bundle.evaluate(fingerprint_path=elsewhere)["metrics"]["positive_trials"] == 1


def test_sidecar_hash_is_over_exact_file_bytes_not_canonical_json(bundle):
    with bundle.fingerprint_path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    with pytest.raises(ValueError, match="file hash mismatch"):
        bundle.evaluate()


def test_v3_summary_must_match_validated_sidecar(bundle):
    bundle.model["angles_deg"] = bundle.model["angles_deg"][:-1]
    bundle.save()
    with pytest.raises(ValueError, match="summary mismatch"):
        bundle.evaluate()


def test_v3_never_silently_activates_a_replaced_candidate(bundle):
    bundle.fingerprint["activation_allowed"] = False
    bundle.fingerprint_path.write_text(json.dumps(bundle.fingerprint), encoding="utf-8")
    digest = EVALUATE.file_sha256(bundle.fingerprint_path)
    bundle.model["fingerprint_sha256"] = bundle.identity["fingerprint_sha256"] = digest
    bundle.save()
    with pytest.raises(ValueError, match="not been activated"):
        bundle.evaluate()


def test_v3_rejects_different_valid_noise_profile(bundle):
    write_wav(bundle.root / "other-profile.wav", 10)
    save_profile(build_profile_from_wav(bundle.root / "other-profile.wav"), bundle.profile_path)
    with pytest.raises(ValueError, match="noise profile does not match"):
        bundle.evaluate()


@pytest.mark.parametrize("version", [None, "cross-spectrum-fingerprint-v1:chunks=12:step=1:interp=16",
                                     "cross-spectrum-fingerprint-v2:chunks=12:step=2:interp=16",
                                     "cross-spectrum-fingerprint-v2:chunks=99:step=1:interp=16",
                                     "cross-spectrum-fingerprint-v2:chunks=12:step=1:interp=8"])
def test_v3_rejects_missing_or_incompatible_estimator_version(bundle, version):
    bundle.identity["estimator_version"] = version
    bundle.save()
    with pytest.raises(ValueError, match="estimator_version"):
        bundle.evaluate()


def test_v3_uses_frozen_smoothing_instead_of_current_default(bundle):
    bundle.identity["estimator_version"] = "cross-spectrum-fingerprint-v2:chunks=7:step=1:interp=16"
    bundle.save()
    config = EVALUATE.localizer_config(bundle.fingerprint, bundle.profile, bundle.identity, strict_identity=True)
    engine = EVALUATE.Localizer(config)
    EVALUATE.validate_replay_version(engine, bundle.identity)
    assert engine.spectral_smoothing_frames == 7


def test_v3_rejects_processing_version_change(bundle):
    bundle.identity["processing_version"] = "noise-profile-srp-v1:chunks=6:interp=16"
    bundle.save()
    with pytest.raises(ValueError, match="v3 processing_version"):
        bundle.evaluate()


def test_v3_rejects_temporal_policy_change(bundle):
    bundle.identity["runtime_policy"]["temporal_policy"] = "unknown_policy"
    bundle.save()
    with pytest.raises(ValueError, match="runtime temporal policy"):
        bundle.evaluate()


def test_direct_fingerprint_file_legacy_entry_still_replays(bundle):
    bundle.model = copy.deepcopy(bundle.fingerprint)
    bundle.save()
    assert bundle.evaluate()["metrics"]["positive_trials"] == 1


def test_legacy_template_model_is_not_misread_as_a_fingerprint(bundle):
    model = {"templates": [{"azimuth_deg": angle, "delays_samples": delays}
                            for angle, delays in [(-45, [-3, 1, 4]), (0, [0, 0, 0]), (45, [3, -1, -4])]]}
    config = EVALUATE.localizer_config(model, bundle.profile)
    assert EVALUATE.Localizer(config)._mode == "empirical"
    assert "steering_fingerprint_model" not in config
