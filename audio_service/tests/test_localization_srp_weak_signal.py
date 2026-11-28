"""Synthetic-only opt-in SRP weak activity and stricter spatial admission tests."""
import wave

import numpy as np
import pytest

from localization.dsp import Localizer
from localization.noise_profile import build_profile_from_wav
from test_localization_srp_consistency import pcm_for
from test_localization_srp_integration import model


@pytest.fixture(scope="module")
def quiet_profile(tmp_path_factory):
    path = tmp_path_factory.mktemp("srp-weak") / "ambient.wav"
    quiet = np.random.default_rng(119).integers(-6, 7, (24 * 1024, 6), dtype=np.int16)
    with wave.open(str(path), "wb") as target:
        target.setparams((6, 2, 16000, 0, "NONE", "not compressed"))
        target.writeframes(quiet.astype("<i2").tobytes())
    return build_profile_from_wav(path)


def config(profile, **overrides):
    return {"noise_profile": profile, "srp_phat_model": model(), "calibrated": True,
            "frame_samples": 1024, "spectral_smoothing_frames": 3,
            "temporal_confirmation_frames": 2, "min_level_dbfs": -62, "min_snr_db": 6,
            **overrides}


def weak_pcm(azimuth=30):
    return pcm_for(model(), azimuth, 30) * .0045


def settle(engine, signal, frames=6):
    return [engine.process(signal) for _ in range(frames)]


@pytest.mark.parametrize("azimuth", [-177, -90, 0, 30, 90])
def test_weak_broadband_uses_strict_spatial_evidence_and_fresh_confirmation(quiet_profile, azimuth):
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    outputs = settle(engine, weak_pcm(azimuth))
    assert all(row['reason'] == 'warming_up' for row in outputs[:2])
    assert outputs[2]['reason'] == 'unstable'
    assert outputs[2]['confirmation_remaining_frames'] == 1
    last = outputs[-1]
    assert last['valid'], last
    assert last['weak_signal_mode'] and last['activity_gates']['adaptive_weak_signal']
    assert not last['activity_gates']['absolute_level']
    assert -70 <= last['speech_band_level_db'] < -62
    assert last['required_srp_score'] == .62 and last['required_srp_margin'] == .06
    assert last['noise_update_reason'] == 'protected_srp_weak_signal'
    assert not last['noise_updated']
    assert abs((last['azimuth_deg'] - azimuth + 180) % 360 - 180) <= 3
    assert ':weak=bounded-v1:' in last['estimator_version']


def test_disabled_policy_preserves_default_gate_identity_and_fields(quiet_profile):
    default = Localizer(config(quiet_profile))
    disabled = Localizer(config(quiet_profile, srp_weak_signal_enabled=False))
    assert default.estimator_version == disabled.estimator_version
    for signal in [weak_pcm(), pcm_for(model(), 30), np.zeros((1024, 3))]:
        for _ in range(6):
            first, second = default.process(signal), disabled.process(signal)
            assert first == second
            assert 'weak_signal_mode' not in first
            assert 'srp_weak_signal_policy' not in first
            assert 'required_srp_score' not in first
            assert 'adaptive_weak_signal' not in first['activity_gates']
    assert ':weak=' not in default.estimator_version
    result = settle(Localizer(config(quiet_profile)), weak_pcm())[-1]
    assert result['reason'] == 'silence' and not result['valid']


def test_strong_source_keeps_regular_score_and_margin(quiet_profile):
    original = Localizer(config(quiet_profile))
    enabled = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    for _ in range(6):
        a, b = original.process(pcm_for(model(), 30)), enabled.process(pcm_for(model(), 30))
        assert not b['weak_signal_mode']
        for key in ['valid', 'reason', 'azimuth_deg', 'candidate_scores', 'srp_score', 'srp_margin']:
            assert a.get(key) == b.get(key)
    assert b['required_srp_score'] == .35 and b['required_srp_margin'] == .05


@pytest.mark.parametrize('kind', ['silence', 'below_floor', 'tone', 'unavailable_channel', 'uncorrelated'])
def test_activity_failures_do_not_gain_an_angle(quiet_profile, kind):
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    if kind == 'silence':
        signal = np.zeros((1024, 3))
    elif kind == 'below_floor':
        signal = weak_pcm() * .1
    elif kind == 'tone':
        signal = np.tile(np.sin(2 * np.pi * 1000 * np.arange(1024) / 16000)[:, None], (1, 3)) * .0007
    elif kind == 'unavailable_channel':
        signal = weak_pcm()
        signal[:, 0] = 0
    else:
        rng = np.random.default_rng(188)
        for _ in range(12):
            result = engine.process(rng.normal(0, .00054, (1024, 3)))
            assert not result['valid'] and result['azimuth_deg'] is None
        return
    result = settle(engine, signal)[-1]
    assert not result['valid'] and result['azimuth_deg'] is None
    assert engine._stable_frames == 0
    if kind == 'unavailable_channel':
        assert result['reason'] == 'channel_unavailable'


@pytest.mark.parametrize('peak,margin,reason', [(.61, .1, 'srp_low_score'), (.7, .05, 'srp_ambiguous')])
def test_weak_score_and_margin_fail_closed_and_clear_tracking(quiet_profile, monkeypatch, peak, margin, reason):
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    signal = weak_pcm()
    assert settle(engine, signal)[-1]['valid']
    real_score = engine._srp.score

    def insufficient(*args, **kwargs):
        scores, details = real_score(*args, **kwargs)
        best = int(np.argmax(scores))
        scores[:] = peak - margin
        scores[best] = peak
        return scores, details

    monkeypatch.setattr(engine._srp, 'score', insufficient)
    result = engine.process(signal)
    assert result['reason'] == reason and not result['valid']
    assert result['azimuth_deg'] is None and engine._stable_frames == 0
    monkeypatch.setattr(engine._srp, 'score', real_score)
    assert engine.process(signal)['reason'] == 'unstable'
    assert engine.process(signal)['valid']


def test_stricter_regular_threshold_cannot_be_bypassed(quiet_profile):
    stricter = Localizer(config(quiet_profile, srp_weak_signal_enabled=True,
                               srp_min_score=.9, srp_min_margin=.2))
    result = settle(stricter, weak_pcm())[-1]
    assert result['required_srp_score'] == .9 and result['required_srp_margin'] == .2
    lower = Localizer(config(quiet_profile, srp_weak_signal_enabled=True,
                            srp_min_score=.1, srp_min_margin=.01))
    result = settle(lower, weak_pcm())[-1]
    assert result['required_srp_score'] == .62 and result['required_srp_margin'] == .06


def test_silence_and_gap_reset_drop_old_weak_direction(quiet_profile):
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    assert settle(engine, weak_pcm())[-1]['valid']
    result = settle(engine, np.zeros((1024, 3)))[-1]
    assert not result['valid'] and result['azimuth_deg'] is None
    assert engine._stable_frames == 0
    engine.reset()
    assert engine.process(weak_pcm())['reason'] == 'warming_up'
    assert engine.process(weak_pcm())['reason'] == 'warming_up'
    assert engine.process(weak_pcm())['reason'] == 'unstable'
    assert engine.process(weak_pcm())['valid']


def test_weak_signal_still_needs_background_contrast(quiet_profile):
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    signal = weak_pcm()
    first = settle(engine, signal)[-1]
    assert first['valid']
    # Isolate the SNR admission check without changing source direction/level.
    engine._noise_floor = first['speech_band_level_db'] - 2
    result = engine.process(signal)
    assert result['snr_db'] < 2.5
    assert not result['weak_signal_mode'] and not result['valid']
    assert result['azimuth_deg'] is None and engine._stable_frames == 0


def test_enabled_weak_policy_cannot_bypass_band_conflict(quiet_profile, monkeypatch):
    geometry = {**model(), 'frequency_consistency': 'two_equal_bands_v1'}
    engine = Localizer(config(quiet_profile, srp_weak_signal_enabled=True, srp_phat_model=geometry))
    real_score = engine._srp.score

    def conflict(*args, **kwargs):
        scores, details = real_score(*args, **kwargs)
        best = int(np.argmax(scores))
        details[best]['subband_evidence'][0]['conflict_margin'] = .1
        return scores, details

    monkeypatch.setattr(engine._srp, 'score', conflict)
    result = settle(engine, weak_pcm())[-1]
    assert result['weak_signal_mode']
    assert result['reason'] == 'srp_band_conflict' and not result['valid']
    assert result['azimuth_deg'] is None and engine._stable_frames == 0


@pytest.mark.parametrize('options', [
    {'srp_weak_signal_enabled': 'true'}, {'srp_weak_signal_enabled': 1},
    {'srp_weak_signal_enabled': None},
    {'srp_weak_signal_enabled': True, 'srp_phat_model': None},
    {'srp_weak_signal_enabled': True, 'noise_profile': None},
    {'srp_weak_signal_enabled': True, 'min_level_dbfs': -70},
    {'srp_weak_signal_enabled': True, 'min_level_dbfs': float('inf')},
    {'srp_weak_signal_enabled': True, 'min_snr_db': 2.5},
    {'srp_weak_signal_enabled': True, 'min_snr_db': float('nan')},
])
def test_unsupported_or_nonfinite_policy_is_rejected(quiet_profile, options):
    with pytest.raises(ValueError):
        Localizer(config(quiet_profile, **options))


def test_clipping_and_uncalibrated_status_still_block_output(quiet_profile):
    clipped = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    result = settle(clipped, np.sign(weak_pcm()) * .999)[-1]
    assert result['reason'] == 'clipped' and not result['valid']
    uncalibrated = Localizer(config(quiet_profile, srp_weak_signal_enabled=True, calibrated=False))
    result = settle(uncalibrated, weak_pcm())[-1]
    assert result['reason'] == 'uncalibrated' and not result['valid']
