"""Offline v3 replay checks using synthetic PCM and the production DSP."""
import copy
import json

import pytest

from localization.noise_profile import build_profile_from_wav, save_profile
from m1_replay_test_fixtures import Bundle, EVALUATE, write_wav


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
