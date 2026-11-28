"""Diagnostic replay must preserve evidence and refusal denominators."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

try:
    from test_localization_verification_v3 import Bundle
except ModuleNotFoundError:
    from audio_service.tests.test_localization_verification_v3 import Bundle

SPEC = importlib.util.spec_from_file_location(
    "m1_test_comparison", Path(__file__).resolve().parents[1] / "scripts/compare-localization-methods.py")
COMPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COMPARE)


@pytest.fixture
def bundle(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    result = Bundle(session)
    frozen = session / "frozen-runtime"
    frozen.mkdir()
    for source, name in [(result.model_path, "localization-calibration.json"),
                         (result.fingerprint_path, "localization-steering-fingerprint.json"),
                         (result.profile_path, "localization-noise-profile.npz")]:
        shutil.copy2(source, frozen / name)
    return result


def save_dataset(bundle):
    (bundle.root / "verification-dataset.json").write_text(json.dumps(bundle.dataset), encoding="utf-8")


def test_missing_geometry_reports_blocked_and_does_not_mutate_source(bundle):
    before = {p.relative_to(bundle.root): p.read_bytes() for p in bundle.root.rglob("*") if p.is_file()}
    report = COMPARE.compare(bundle.root)
    assert report["challenger"]["status"] == "blocked_missing_measured_geometry"
    assert report["challenger"]["metrics"] is None
    assert report["accuracy_claim_allowed"] is False
    assert report["training_performed"] is False
    assert report["robot_contacted"] is False
    assert report["recording_counts"] == {"positive_trials": 1, "negative_trials": 1}
    assert report["baseline"]["metrics"]["positive_chunks"] == 16
    assert "noise_profile" not in report["baseline"]["requested_config"]
    assert report["baseline"]["effective_runtime"]["spectral_smoothing_frames"] == 12
    assert before == {p.relative_to(bundle.root): p.read_bytes() for p in bundle.root.rglob("*") if p.is_file()}
    json.dumps(report, allow_nan=False)


def test_partial_requires_explicit_flag_and_never_becomes_acceptance(bundle):
    bundle.dataset["completed"] = False
    save_dataset(bundle)
    with pytest.raises(ValueError, match="--allow-partial"):
        COMPARE.compare(bundle.root)
    report = COMPARE.compare(bundle.root, allow_partial=True)
    assert report["source_dataset_completed"] is False
    assert report["partial_session_explicitly_allowed"] is True
    assert report["accuracy_claim_allowed"] is False
    assert json.loads((bundle.root / "verification-dataset.json").read_text())["completed"] is False


def test_development_replay_requires_explicit_role_and_preserves_source(bundle):
    dataset = dict(bundle.dataset, schema="m1-localization-development/v1",
                   dataset_role="development", training_allowed=True)
    (bundle.root/"development-dataset.json").write_text(json.dumps(dataset),encoding="utf-8")
    before = {p.relative_to(bundle.root):p.read_bytes() for p in bundle.root.rglob("*") if p.is_file()}
    with pytest.raises(ValueError,match="schema"):
        COMPARE._recordings(bundle.root.resolve(),dataset,False)
    report = COMPARE.compare(bundle.root,dataset_role="development")
    assert report["source_dataset_role"] == "development"
    assert report["accuracy_claim_allowed"] is False
    assert report["training_performed"] is False
    assert report["recording_counts"] == {"positive_trials":1,"negative_trials":1}
    assert before == {p.relative_to(bundle.root):p.read_bytes() for p in bundle.root.rglob("*") if p.is_file()}


def test_development_replay_rejects_disguised_training_permission(bundle):
    dataset = dict(bundle.dataset,schema="m1-localization-development/v1",dataset_role="development",training_allowed=False)
    with pytest.raises(ValueError,match="isolated"):
        COMPARE._recordings(bundle.root.resolve(),dataset,False,"development")


def test_external_bundle_is_verified_against_current_session(bundle, tmp_path):
    archive = tmp_path / "archive"
    shutil.copytree(bundle.root / "frozen-runtime", archive)
    report = COMPARE.compare(bundle.root, bundle_dir=archive)
    assert report["frozen_bundle_directory"] == str(archive.resolve())
    path = archive / "localization-steering-fingerprint.json"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="hash|checksum"):
        COMPARE.compare(bundle.root, bundle_dir=archive)


@pytest.mark.parametrize("path", ["../positive.wav", "..\\positive.wav", "C:\\positive.wav",
                                  "C:positive.wav", "/positive.wav", "positive.wav:ads"])
def test_wav_paths_cannot_escape_or_use_windows_streams(bundle, path):
    bundle.dataset["recordings"][0]["wav_path"] = path
    save_dataset(bundle)
    with pytest.raises(ValueError, match="unsafe WAV"):
        COMPARE.compare(bundle.root)


def test_wav_hash_tampering_is_rejected(bundle):
    with (bundle.root / "positive.wav").open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        COMPARE.compare(bundle.root)


def test_fingerprint_raw_bytes_not_just_parsed_json_are_bound(bundle):
    path = bundle.root / "frozen-runtime/localization-steering-fingerprint.json"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="fingerprint file hash mismatch"):
        COMPARE.compare(bundle.root)


def test_identity_tampering_is_rejected(bundle):
    bundle.identity["fixed_sha256"] = "f" * 64
    save_dataset(bundle)
    with pytest.raises(ValueError, match="identity checksum"):
        COMPARE.compare(bundle.root)


def test_frozen_version_mismatch_is_rejected(bundle):
    bundle.identity["estimator_version"] = "unknown-estimator"
    save_dataset(bundle)
    with pytest.raises(ValueError, match="estimator_version"):
        COMPARE.compare(bundle.root)


def test_duplicate_trials_cannot_inflate_denominators(bundle):
    bundle.dataset["recordings"].append(dict(bundle.dataset["recordings"][0]))
    save_dataset(bundle)
    with pytest.raises(ValueError, match="duplicate included"):
        COMPARE.compare(bundle.root)


def test_metrics_keep_no_output_and_negative_trials_separate():
    trials = [
        {"kind": "positive", "chunks": 4, "valid_chunks": 2, "errors_deg": [10., 90.]},
        {"kind": "positive", "chunks": 4, "valid_chunks": 0, "errors_deg": []},
        {"kind": "negative", "chunks": 6, "valid_chunks": 3},
    ]
    metrics = COMPARE.summarize_trials(trials)
    assert metrics["positive_trials"] == 2
    assert metrics["positive_no_output_trials"] == 1
    assert metrics["positive_no_output_chunks"] == 6
    assert metrics["positive_within_30_deg_all_chunks_rate"] == 1 / 8
    assert metrics["positive_within_30_deg_given_output_rate"] == 1 / 2
    assert metrics["negative_false_output_rate"] == 3 / 6
    assert metrics["mean_abs_error_deg_given_output"] == 50


@pytest.mark.parametrize("weak_signal", [False, True])
@pytest.mark.parametrize("fusion", [False, True])
def test_challenger_uses_same_pcm_and_preserves_geometry_assumptions(bundle, tmp_path, monkeypatch, weak_signal, fusion):
    geometry = {"schema": "test-geometry", "geometry_source": "operator measurement +/- 1 cm",
                "channel_delay_source": "zero assumed, not measured", "deployment_allowed": False}
    path = tmp_path / "geometry.json"
    path.write_text(json.dumps(geometry), encoding="utf-8")
    configs, chunks_seen = [], []

    class FakeLocalizer:
        def __init__(self, config):
            configs.append(config)
            self.config = config
            self.count = 0
            self.processing_version = bundle.identity["processing_version"]
            self.estimator_version = bundle.identity["estimator_version"]
            self.temporal_policy = "fresh_consecutive_v1"
            self.temporal_confirmation_frames = 3

        def process(self, chunk):
            self.count += 1
            chunks_seen.append(chunk.tobytes())
            valid = self.count == 2
            return {"valid": valid, "reason": None if valid else "warming_up",
                    "warmup": not valid, "azimuth_deg": 15. if valid else None,
                    "spectral_smoothing_frames": 12}

    monkeypatch.setattr(COMPARE, "Localizer", FakeLocalizer)
    report = COMPARE.compare(bundle.root, path, srp_weak_signal=weak_signal, fingerprint_fusion=fusion)
    assert len(configs) == 4  # Fresh temporal state per clip for both methods.
    assert chunks_seen[:32] == chunks_seen[32:]
    assert "steering_fingerprint_model" in configs[0]
    assert "steering_fingerprint_model" not in configs[2]
    assert configs[2]["srp_phat_model"] == geometry
    assert "srp_weak_signal_enabled" not in configs[0]
    assert configs[2].get("srp_weak_signal_enabled", False) is weak_signal
    assert report["srp_weak_signal_candidate_enabled"] is weak_signal
    assert "srp_fingerprint_fusion_model" not in configs[0]
    assert ("srp_fingerprint_fusion_model" in configs[2]) is fusion
    assert report["fingerprint_fusion_candidate_enabled"] is fusion
    if fusion:
        assert configs[2]["srp_fingerprint_fusion_model"] == configs[0]["steering_fingerprint_model"]
    assert configs[2]["spectral_smoothing_frames"] == configs[0]["fingerprint_smoothing_frames"] == 12
    assert report["challenger"]["requested_config"]["srp_phat_model"] == geometry
    assert report["baseline"]["trials"][0]["first_valid_output_seconds_from_clip_start"] == .128
    assert report["challenger"]["metrics"]["negative_false_output_chunks"] == 1


def test_weak_candidate_cannot_silently_run_without_geometry(bundle):
    with pytest.raises(ValueError, match="explicit geometry"):
        COMPARE.compare(bundle.root, srp_weak_signal=True)
    with pytest.raises(ValueError, match="boolean"):
        COMPARE.compare(bundle.root, srp_weak_signal="false")
    with pytest.raises(ValueError, match="explicit low-band geometry"):
        COMPARE.compare(bundle.root, fingerprint_fusion=True)
    with pytest.raises(ValueError, match="boolean"):
        COMPARE.compare(bundle.root, fingerprint_fusion="false")


def test_cli_refuses_session_output_and_overwrite_before_replay(bundle, tmp_path, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("must reject unsafe output before replay")
    monkeypatch.setattr(COMPARE, "compare", never)
    for output in [bundle.root / "diagnostic.json", tmp_path / "existing.json"]:
        if output.name == "existing.json":
            output.write_text("keep", encoding="utf-8")
        with pytest.raises(SystemExit) as error:
            COMPARE.main(["--session", str(bundle.root), "--output", str(output)])
        assert error.value.code == 2
    assert (tmp_path / "existing.json").read_text() == "keep"


def test_cli_writes_new_external_artifact(bundle, tmp_path):
    output = tmp_path / "reports/diagnostic.json"
    assert COMPARE.main(["--session", str(bundle.root), "--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["accuracy_claim_allowed"] is False
