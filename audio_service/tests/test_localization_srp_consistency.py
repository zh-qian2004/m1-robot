"""Synthetic-only checks for frequency-consistent selective SRP output.

No recorded verification audio or labels are read by this module. Conflicting
spectra describe valid source-plus-independent-noise covariance at every bin.
"""
import copy
import wave

import numpy as np
import pytest

from localization.dsp import Localizer
from localization.noise_profile import build_profile_from_wav
from localization.srp_phat import SrpPhatModel
from test_localization_dsp import coherent_pcm
from test_localization_srp_phat import error, geometry, spectra


POLICY = "two_equal_bands_v1"


def guarded_geometry(**overrides):
    return geometry(frequency_consistency=POLICY, **overrides)


def split_spectra(value, low_azimuth=0, high_azimuth=180, nfft=2048):
    low = spectra(value, low_azimuth, 30, nfft=nfft)
    high = spectra(value, high_azimuth, 30, nfft=nfft)
    mask = np.fft.rfftfreq(nfft, 1/16000) < 2100
    power = high[0].copy()
    cross = high[1].copy()
    noise = high[2].copy()
    # Low band has common source power 100 plus independent noise power 100;
    # its cross spectrum remains the source cross spectrum (no impossible PSD).
    # Both halves have sufficient support but the cleaner high half dominates
    # full-band PHAT weighting. This is not a tuned production threshold.
    power[mask] = low[0][mask] + 99
    cross[:, mask] = low[1][:, mask]
    return power, cross, noise


@pytest.fixture(scope="module")
def profile(tmp_path_factory):
    path = tmp_path_factory.mktemp("srp-consistency") / "quiet.wav"
    quiet = np.random.default_rng(491).integers(-6, 7, (24*1024, 6), dtype=np.int16)
    with wave.open(str(path), "wb") as target:
        target.setparams((6, 2, 16000, 0, "NONE", "not compressed"))
        target.writeframes(quiet.astype("<i2").tobytes())
    return build_profile_from_wav(path)


def engine(profile, *, policy=POLICY, **model_options):
    model = geometry(**model_options)
    if policy is not None:
        model["frequency_consistency"] = policy
    return Localizer({"noise_profile": profile, "frame_samples": 1024,
                      "sample_rate": 16000, "channel_indices": [0, 2, 3],
                      "spectral_smoothing_frames": 5, "temporal_confirmation_frames": 2,
                      "min_level_dbfs": -62, "min_snr_db": 6, "calibrated": True,
                      "srp_phat_model": model})


def pcm_for(value, azimuth, elevation=30):
    az, el = np.deg2rad([azimuth, elevation])
    u = [np.cos(az)*np.cos(el), np.sin(az)*np.cos(el), np.sin(el)]
    arrivals = -np.asarray(value["microphones_m"]) @ u * 16000/343
    arrivals += np.asarray(value["channel_delay_samples"])
    return coherent_pcm(arrivals)


@pytest.mark.parametrize("azimuth,elevation", [
    (0, 0), (0, 50), (60, 30), (-60, 30), (90, 40), (-90, 40),
    (150, 30), (-150, 30), (180, 0), (-177, 40), (177, 40),
])
def test_real_front_rear_side_and_elevated_sources_survive(profile, azimuth, elevation):
    loc = engine(profile)
    signal = pcm_for(loc.config["srp_phat_model"], azimuth, elevation)
    outputs = [loc.process(signal) for _ in range(7)]
    result = outputs[-1]
    assert result["valid"], result
    assert error(result["azimuth_deg"], azimuth) <= 3
    assert result["elevation_deg"] is None
    assert result["srp_frequency_consistency"] == POLICY
    assert len(result["srp_subband_evidence"]) == 2
    assert result["estimator_version"].startswith("geometry-srp-phat-v2:")


def test_guard_does_not_change_candidate_scores_or_select_another_direction():
    value = geometry()
    observation = split_spectra(value)
    legacy = SrpPhatModel(value)
    enabled = SrpPhatModel({**value, "frequency_consistency": POLICY})
    off = SrpPhatModel({**value, "frequency_consistency": "off"})
    scores, details = legacy.score(*observation, nfft=2048, sample_rate=16000)
    candidate, checked = enabled.score(*observation, nfft=2048, sample_rate=16000)
    disabled, off_details = off.score(*observation, nfft=2048, sample_rate=16000)
    np.testing.assert_array_equal(candidate, scores)
    np.testing.assert_array_equal(disabled, scores)
    assert off_details == details
    assert all("subband_evidence" not in item for item in details)
    winner = int(np.argmax(scores))
    assert error(enabled.search_angles[winner], 180) <= 3
    bands = checked[winner]["subband_evidence"]
    assert all(band["supported"] for band in bands)
    assert error(bands[0]["best_azimuth_deg"], 0) < .01
    assert error(bands[1]["best_azimuth_deg"], 180) < .01
    assert bands[0]["conflict_margin"] > .05


def test_nearby_band_peaks_are_not_automatically_a_conflict():
    value = guarded_geometry()
    model = SrpPhatModel(value)
    observation = split_spectra(value, low_azimuth=0, high_azimuth=9)
    scores, details = model.score(*observation, nfft=2048, sample_rate=16000)
    bands = details[int(np.argmax(scores))]["subband_evidence"]
    assert all(band["supported"] and band["near_score"] > .99 for band in bands)
    assert all(band["conflict_margin"] <= .05 for band in bands)


@pytest.mark.parametrize("missing_half", [0, 1])
def test_support_cannot_be_borrowed_from_other_band(missing_half):
    value = guarded_geometry()
    power, cross, noise = spectra(value, 30, 30, nfft=2048)
    f = np.fft.rfftfreq(2048, 1/16000)
    mask = f < 2100 if missing_half == 0 else f >= 2100
    power[mask] = noise[mask]
    cross[:, mask] = 0
    model = SrpPhatModel(value)
    scores, details = model.score(power, cross, noise, nfft=2048, sample_rate=16000)
    assert np.isfinite(scores).all()
    bands = details[int(np.argmax(scores))]["subband_evidence"]
    assert bands[missing_half]["supported"] is False
    assert bands[missing_half]["near_score"] is None
    assert bands[1-missing_half]["supported"] is True


def install_ensemble_spectrum(loc, monkeypatch, observation):
    """Inject a valid ensemble after actual PCM preprocessing, not fake scores.

    This isolates the decision/tracking contract while keeping activity,
    warmup and the real scorer. Production thresholds are unchanged.
    """
    original = loc._profile_curves
    power, cross, _ = observation

    def curves(values, voice_samples=None):
        result = original(values, voice_samples)
        loc._averaged_power = power.copy()
        loc._averaged_cross = cross.copy()
        return result

    monkeypatch.setattr(loc, "_profile_curves", curves)


def test_conflicting_bands_veto_stable_peak_and_clear_tracking(profile, monkeypatch):
    loc = engine(profile)
    value = loc.config["srp_phat_model"]
    good = pcm_for(value, 180, 30)
    for _ in range(7):
        result = loc.process(good)
    assert result["valid"]
    install_ensemble_spectrum(loc, monkeypatch, split_spectra(value))
    result = loc.process(good)
    assert not result["valid"]
    assert result["reason"] in {"srp_band_low_score", "srp_band_conflict"}
    assert result["candidate_accepted"] is False
    assert result["azimuth_deg"] is None
    assert loc._last_candidate_vector is None
    assert loc._smooth_vector is None
    assert loc._stable_frames == 0
    assert result["srp_score"] >= loc.srp_min_score
    assert result["srp_margin"] >= loc.srp_min_margin
    # Disable just this policy: the same physical ensemble must pass v1, proving
    # rejection above is not an unrelated energy or old full-band gate.
    old = engine(profile, policy="off")
    install_ensemble_spectrum(old, monkeypatch, split_spectra(value))
    for _ in range(7):
        old_result = old.process(good)
    assert old_result["valid"], old_result


def test_missing_frequency_half_fails_closed_in_streaming_path(profile, monkeypatch):
    loc = engine(profile)
    value = loc.config["srp_phat_model"]
    power, cross, noise = spectra(value, 30, 30, nfft=2048)
    mask = np.fft.rfftfreq(2048, 1/16000) < 2100
    power[mask] = noise[mask]
    cross[:, mask] = 0
    install_ensemble_spectrum(loc, monkeypatch, (power, cross, noise))
    signal = pcm_for(value, 30)
    for _ in range(7):
        result = loc.process(signal)
    assert not result["valid"]
    assert result["reason"] == "srp_band_support"
    assert result["azimuth_deg"] is None


def test_policy_is_explicit_and_changes_model_and_estimator_identity(profile):
    old = engine(profile, policy=None)
    explicit_off = engine(profile, policy="off")
    new = engine(profile)
    assert old.estimator_version.startswith("geometry-srp-phat-v1:")
    assert explicit_off.estimator_version.startswith("geometry-srp-phat-v1:")
    assert new.estimator_version.startswith("geometry-srp-phat-v2:")
    assert new._srp.model_sha256 != old._srp.model_sha256
    assert new.estimator_version != old.estimator_version


@pytest.mark.parametrize("policy", [True, None, "auto", "", {"enabled": True}])
def test_invalid_consistency_policy_rejected(policy):
    with pytest.raises(ValueError, match="frequency_consistency"):
        SrpPhatModel(geometry(frequency_consistency=policy))


@pytest.mark.parametrize("separation", [0, 181, float("nan")])
def test_invalid_comparison_radius_rejected(separation):
    value = guarded_geometry()
    with pytest.raises(ValueError, match="peak_separation_deg"):
        SrpPhatModel(value).score(*spectra(value, 0), nfft=1024, sample_rate=16000,
                                peak_separation_deg=separation)


def test_radius_with_no_competing_grid_direction_fails_explicitly():
    # 360/8 = 45 points, so this otherwise legal grid has no exact antipode.
    value = guarded_geometry(azimuth_step_deg=8)
    with pytest.raises(ValueError, match="no competing grid direction"):
        SrpPhatModel(value).score(*spectra(value, 0), nfft=1024, sample_rate=16000,
                                peak_separation_deg=180)


def test_observation_and_geometry_are_not_changed_by_guard():
    value = guarded_geometry()
    original = copy.deepcopy(value)
    observation = split_spectra(value)
    saved = [array.copy() for array in observation]
    SrpPhatModel(value).score(*observation, nfft=2048, sample_rate=16000)
    assert value == original
    for actual, expected in zip(observation, saved):
        np.testing.assert_array_equal(actual, expected)
