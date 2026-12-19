"""Shared localization replay bundles; this module is not a test suite."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import wave

import numpy as np

from localization.noise_profile import build_profile_from_wav, save_profile
from m1_localization_test_fixtures import fingerprint_model


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EVALUATE = load_script("m1_test_v3_evaluation", "evaluate-localization-verification.py")
COMPARE = load_script("m1_test_comparison", "compare-localization-methods.py")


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
        self.model = {
            "schema": "m1-localization-calibration/v3",
            "mode": "empirical_cross_spectrum",
            "fingerprint_file": "data/localization-steering-fingerprint.json",
            "fingerprint_sha256": EVALUATE.file_sha256(self.fingerprint_path),
            "angles_deg": self.fingerprint["angles_deg"],
            "resolution_deg": 45.,
            "noise_profile_id": self.profile["profile_id"],
            "processing_version": "noise-profile-srp-v1:chunks=5:interp=16",
        }
        self.identity = {
            "noise_profile_id": self.profile["profile_id"],
            "processing_version": self.model["processing_version"],
            "fingerprint_sha256": self.model["fingerprint_sha256"],
            "estimator_version": "cross-spectrum-fingerprint-v2:chunks=12:step=1:interp=16",
            "runtime_policy": {
                "temporal_policy": "fresh_consecutive_v1",
                "temporal_confirmation_frames": 3,
                "recent_observation_max_age_ms": 3000.,
                "stale_after_ms": 500.,
            },
        }
        write_wav(root / "positive.wav", 2, amplitude=300)
        write_wav(root / "negative.wav", 3)
        self.dataset = {
            "schema": "m1-localization-independent-verification/v1",
            "completed": True,
            "dataset_role": "verification_only",
            "training_allowed": False,
            "sample_rate": 16000,
            "channels": 6,
            "channel_indices": [0, 2, 3],
            "source_position_reference": "phone_body_center_approximation",
            "source_extent_measured": False,
            "fixed_version": {"identity": self.identity},
            "recordings": [
                {
                    "wav_path": "positive.wav",
                    "included": True,
                    "kind": "positive",
                    "sha256": EVALUATE.file_sha256(root / "positive.wav"),
                    "expected_azimuth_deg": 15.,
                    "distance_m": 1.,
                    "source_height_m": 1.5,
                },
                {
                    "wav_path": "negative.wav",
                    "included": True,
                    "kind": "negative",
                    "sha256": EVALUATE.file_sha256(root / "negative.wav"),
                    "condition": "ambient",
                },
            ],
        }
        self.save()

    def save(self):
        self.identity["model_sha256"] = EVALUATE.canonical_sha256(self.model)
        self.model_path.write_text(json.dumps(self.model), encoding="utf-8")
        (self.root / "verification-dataset.json").write_text(json.dumps(self.dataset), encoding="utf-8")

    def evaluate(self, **kwargs):
        return EVALUATE.evaluate(self.root, self.model_path, self.profile_path, **kwargs)


def comparison_bundle(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    result = Bundle(session)
    frozen = session / "frozen-runtime"
    frozen.mkdir()
    for source, name in [
        (result.model_path, "localization-calibration.json"),
        (result.fingerprint_path, "localization-steering-fingerprint.json"),
        (result.profile_path, "localization-noise-profile.npz"),
    ]:
        shutil.copy2(source, frozen / name)
    return result
