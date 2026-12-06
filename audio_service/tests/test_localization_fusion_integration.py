"""Synthetic streaming checks for opt-in geometry/fingerprint fusion and weak gates."""
import copy

import numpy as np
import pytest

from localization.dsp import Localizer
from localization.srp_phat import SrpPhatModel
from test_localization_fingerprint import model as fingerprint_fixture
from test_localization_srp_consistency import pcm_for
from test_localization_srp_integration import model as geometry_fixture
from test_localization_srp_weak_signal import quiet_profile  # shared synthetic ambient fixture


def fingerprint():
    """Adapt the existing schema fixture to independent analytic propagation."""
    value = fingerprint_fixture()
    geometry = geometry_fixture()
    positions = np.asarray(geometry['microphones_m'])
    offsets = np.asarray(geometry['channel_delay_samples'])
    frequencies = np.asarray(value['frequency_hz'])
    elevation = np.deg2rad(30)
    for template in value['templates']:
        azimuth = np.deg2rad(template['azimuth_deg'])
        direction = [np.cos(elevation)*np.cos(azimuth), np.cos(elevation)*np.sin(azimuth), np.sin(elevation)]
        arrivals = -(positions @ direction)/343 + offsets/16000
        for pair, (first, second) in zip(template['pairs'], [(0, 1), (0, 2), (1, 2)]):
            phase = -2*np.pi*frequencies*(arrivals[first]-arrivals[second])
            pair.update(phase_real=np.cos(phase).tolist(), phase_imag=np.sin(phase).tolist(),
                        level_ratio_db=[0.0]*len(frequencies))
    return value


def config(profile, **overrides):
    return {'noise_profile': profile, 'srp_phat_model': {**geometry_fixture(), 'low_hz': 400, 'high_hz': 2100},
            'srp_fingerprint_fusion_model': fingerprint(), 'calibrated': True,
            'frame_samples': 1024, 'spectral_smoothing_frames': 3,
            'temporal_confirmation_frames': 2, 'min_level_dbfs': -62, 'min_snr_db': 6, **overrides}


def signal(angle=90, weak=False):
    return pcm_for(geometry_fixture(), angle, 30) * (.0045 if weak else 1)


def settle(engine, samples, frames=6):
    return [engine.process(samples) for _ in range(frames)]


def test_fingerprint_weak_signal_can_be_disabled_without_blocking_normal_sound(quiet_profile):
    options = config(quiet_profile, srp_phat_model=None, srp_fingerprint_fusion_model=None,
                     steering_fingerprint_model=fingerprint(), fingerprint_weak_signal_enabled=False)
    weak = settle(Localizer(options), signal(0, weak=True))[-1]
    assert weak['reason'] == 'silence' and not weak['valid']
    assert weak['activity_gates']['adaptive_weak_signal'] is False
    assert weak['effective_thresholds']['fingerprint_weak_signal_enabled'] is False

    normal = settle(Localizer(options), signal(0))[-1]
    assert normal['valid'], normal


@pytest.mark.parametrize('weak', [False, True])
@pytest.mark.parametrize('angle', [-90, 0, 90, -180])
def test_fused_stream_retains_warmup_fresh_confirmation_and_explicit_identity(quiet_profile, weak, angle):
    loc = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    output = settle(loc, signal(angle, weak))
    assert [r['reason'] for r in output[:3]] == ['warming_up', 'warming_up', 'unstable']
    last = output[-1]
    assert last['valid'], last
    assert abs((last['azimuth_deg']-angle+180) % 360-180) <= 3
    assert last['source'] == 'geometry_fingerprint_fusion'
    assert last['fusion_policy'] == 'equal_low_geometry_fingerprint_v1'
    assert last['estimator_version'].startswith('geometry-fingerprint-fusion-v1:')
    assert last['geometry_model_sha256'] != last['fusion_model_sha256']
    assert last['fingerprint_model_sha256'] != last['fusion_model_sha256']
    assert last['fusion_score'] == pytest.approx(
        .5*last['fusion_geometry_score'] + last['fusion_fingerprint_score']-.5, abs=1e-6)
    assert last['weak_signal_mode'] == weak
    assert last['required_srp_score'] == (.62 if weak else .35)
    assert last['required_srp_margin'] == (.06 if weak else .05)
    assert last['noise_profile_id'] == quiet_profile['profile_id']
    assert not last['noise_updated']


def test_missing_fusion_option_and_explicit_none_leave_existing_srp_unchanged(quiet_profile):
    original = config(quiet_profile)
    original.pop('srp_fingerprint_fusion_model')
    implicit = Localizer(original)
    explicit = Localizer({**original, 'srp_fingerprint_fusion_model': None})
    for source in [signal(), signal(weak=True), np.zeros((1024, 3))]:
        for _ in range(6):
            a, b = implicit.process(source), explicit.process(source)
            assert a == b
            assert a['source'] == 'geometry_srp_phat'
            assert 'fusion_model_sha256' not in a
            assert 'fusion_score' not in a


@pytest.mark.parametrize('options,match', [
    ({'srp_phat_model': None}, 'explicit low-band'),
    ({'steering_fingerprint_model': fingerprint()}, 'exactly one'),
    ({'calibration_templates': [{'label': 'front'}]}, 'exactly one'),
    ({'noise_profile': None}, 'noise profile'),
    ({'spectral_smoothing_frames': 1}, 'two averaged'),
    ({'srp_phat_model': geometry_fixture()}, '400-2100'),
])
def test_invalid_streaming_combinations_fail_explicitly(quiet_profile, options, match):
    with pytest.raises(ValueError, match=match):
        Localizer(config(quiet_profile, **options))


def test_fused_winner_not_geometry_winner_supplies_runtime_diagnostics(quiet_profile, monkeypatch):
    loc = Localizer(config(quiet_profile))
    geometry_best = int(np.flatnonzero(loc._srp.search_angles == 0)[0])
    fused_best = int(np.flatnonzero(loc._srp.search_angles == 90)[0])
    real_score = SrpPhatModel.score

    def geometry_scores(model, *args, **kwargs):
        _, details = real_score(model, *args, **kwargs)
        scores = np.full(len(model.search_angles), -.5)
        scores[geometry_best] = 1.0
        scores[fused_best] = .7
        for index, row in enumerate(details):
            row['candidate_delays_samples'] = [index+.1, index+.2, index+.3]
        return scores, details

    def fingerprint_scores(*args, **kwargs):
        scores = np.full(len(loc._srp.fingerprint.search_angles), .1)
        scores[loc._srp.fingerprint.search_angles == 0] = .4
        scores[loc._srp.fingerprint.search_angles == 90] = 1.0
        return scores, [None]*len(scores)

    monkeypatch.setattr(SrpPhatModel, 'score', geometry_scores)
    monkeypatch.setattr(loc._srp.fingerprint, 'score', fingerprint_scores)
    result = settle(loc, signal())[-1]
    assert result['valid'] and result['candidate_azimuth_deg'] == 90
    assert result['candidate_pairs_tdoa_samples'] == [fused_best+.1, fused_best+.2, fused_best+.3]
    assert result['fusion_geometry_score'] == .7 and result['fusion_fingerprint_score'] == 1
    assert result['fusion_score'] == pytest.approx(.85)


def test_fingerprint_content_changes_fusion_version_without_changing_geometry_hash(quiet_profile):
    first_config = config(quiet_profile)
    first = Localizer(first_config)
    changed = copy.deepcopy(first_config)
    changed['srp_fingerprint_fusion_model']['templates'][0]['pairs'][0]['level_ratio_db'][0] = .1
    second = Localizer(changed)
    assert first.estimator_version != second.estimator_version
    assert first._srp.model_sha256 != second._srp.model_sha256
    assert first._srp.fingerprint_model_sha256 != second._srp.fingerprint_model_sha256
    assert first._srp.geometry_model_sha256 == second._srp.geometry_model_sha256


def test_cache_reused_and_gap_requires_new_confirmation(quiet_profile):
    loc = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    source = signal(weak=True)
    assert settle(loc, source)[-1]['valid']
    cache = loc._srp._cache
    loc.process(source)
    assert loc._srp._cache is cache
    loc.reset()
    assert [row['reason'] for row in settle(loc, source, 3)] == ['warming_up', 'warming_up', 'unstable']
    assert loc.process(source)['valid']
    assert loc._srp._cache is cache


@pytest.mark.parametrize('reason,peak,margin', [('srp_low_score', .61, .1), ('srp_ambiguous', .7, .05)])
def test_weak_fusion_refusal_clears_direction_and_requires_two_fresh_frames(quiet_profile, monkeypatch, reason, peak, margin):
    loc = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    source = signal(weak=True)
    assert settle(loc, source)[-1]['valid']
    real_score = loc._srp.score

    def rejected(*args, **kwargs):
        scores, details = real_score(*args, **kwargs)
        winner = int(np.argmax(scores))
        scores[:] = peak-margin
        scores[winner] = peak
        return scores, details

    monkeypatch.setattr(loc._srp, 'score', rejected)
    result = loc.process(source)
    assert result['reason'] == reason and result['azimuth_deg'] is None and not result['valid']
    assert loc._stable_frames == 0
    monkeypatch.setattr(loc._srp, 'score', real_score)
    assert loc.process(source)['reason'] == 'unstable'
    assert loc.process(source)['valid']
    last = settle(loc, np.zeros((1024, 3)))[-1]
    assert not last['valid'] and last['azimuth_deg'] is None


def test_weak_source_remains_rejected_when_opt_in_is_absent(quiet_profile):
    loc = Localizer(config(quiet_profile))
    result = settle(loc, signal(weak=True))[-1]
    assert result['reason'] == 'silence' and not result['valid']
    assert 'weak_signal_mode' not in result


def test_strong_fusion_does_not_inherit_weak_score_floor(quiet_profile, monkeypatch):
    loc = Localizer(config(quiet_profile, srp_weak_signal_enabled=True))
    real_score = loc._srp.score

    def moderate_confidence(*args, **kwargs):
        scores, details = real_score(*args, **kwargs)
        winner = int(np.argmax(scores))
        scores[:] = .3
        scores[winner] = .61
        return scores, details

    monkeypatch.setattr(loc._srp, 'score', moderate_confidence)
    result = settle(loc, signal())[-1]
    assert result['valid'] and not result['weak_signal_mode']
    assert result['required_srp_score'] == .35 and result['fusion_score'] == .61
