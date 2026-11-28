"""Fusion math, model identity, rejection and component-diagnostic contracts."""
import copy
import json
from unittest.mock import patch

import numpy as np
import pytest

from localization.fusion import GeometryFingerprintFusionModel, POLICY_TAG
from localization.srp_phat import SrpPhatModel, MAX_STEERING_BYTES


def geometry(**extra):
    return {"schema": "m1-localization-srp-geometry/v1", "sample_rate": 16000,
            "channel_indices": [0, 2, 3], "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
            "microphones_m": [[0, 0, 0], [.05, .03, 0], [.05, -.03, 0]],
            "channel_delay_samples": [0, 0, 0], "geometry_source": "synthetic test fixture",
            "low_hz": 400, "high_hz": 2100, **extra}


def fingerprint():
    value = geometry()
    frequencies = np.arange(32, 160)*16000/1024
    angles = list(range(-180, 180, 30))
    templates = []
    for angle in angles:
        direction = np.array([np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle)), 0])
        arrival = -np.asarray(value['microphones_m']) @ direction / 343
        pairs = []
        for (i, j), name in zip([(0, 1), (0, 2), (1, 2)], ['rear-left', 'rear-right', 'left-right']):
            phase = np.exp(-2j*np.pi*frequencies*(arrival[i]-arrival[j]))
            pairs.append({'pair':name, 'phase_real':phase.real.tolist(), 'phase_imag':phase.imag.tolist(),
                          'reliability':np.ones(len(frequencies)).tolist(), 'level_ratio_db':np.zeros(len(frequencies)).tolist()})
        templates.append({'azimuth_deg':angle, 'pairs':pairs})
    return {'schema':'m1-localization-steering-fingerprint/v1', 'mode':'empirical_cross_spectrum',
            'sample_rate':16000, 'channel_indices':[0,2,3], 'channel_mapping':['rear','left_shoulder','right_shoulder'],
            'nfft':1024, 'frequency_hz':frequencies.tolist(), 'angles_deg':angles, 'templates':templates,
            'activation_allowed':True, 'development_evidence':{'predictions':48, 'exact_rate':1.0}}


def observation(angle=0, nfft=2048):
    frequencies = np.fft.rfftfreq(nfft, 1/16000)
    direction = np.array([np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle)), 0])
    arrival = -np.asarray(geometry()['microphones_m']) @ direction / 343
    pressure = 10*np.exp(-2j*np.pi*frequencies[:, None]*arrival[None, :])
    return (abs(pressure)**2+1,
            np.array([pressure[:, i]*pressure[:, j].conj() for i,j in [(0,1),(0,2),(1,2)]]),
            np.ones((len(frequencies),3)))


@pytest.mark.parametrize('angle', [-180, -90, 0, 90])
def test_analytic_matched_components_preserve_sign_and_bounds(angle):
    model = GeometryFingerprintFusionModel(geometry(), fingerprint())
    scores, details = model.score(*observation(angle), nfft=2048, sample_rate=16000)
    best = int(np.argmax(scores))
    assert model.search_angles[best] == angle
    assert np.all(scores >= -1) and np.all(scores <= 1)
    assert scores[best] > .99
    assert details[best]['fusion_policy'] == POLICY_TAG
    assert details[best]['component_diagnostics'] == 'low_frequency_geometry_only'


def test_joint_winner_gets_its_own_geometry_detail():
    model = GeometryFingerprintFusionModel(geometry(), fingerprint())
    gs = np.zeros(120); gs[0] = .9; gs[1] = .6
    fs = np.full(360, .1); fs[3] = 1
    details = [{'candidate_delays_samples':[float(i)]*3} for i in range(120)]
    with patch.object(SrpPhatModel, 'score', return_value=(gs, details)) as geom_score:
        with patch.object(model.fingerprint, 'score', return_value=(fs, [{}]*360)):
            scores, result = model.score(*observation(), nfft=2048, sample_rate=16000, details_for_best_only=True)
    best = int(np.argmax(scores))
    assert best == 1 and np.argmax(gs) == 0
    assert result[1]['candidate_delays_samples'] == [1.0]*3
    assert sum(row is not None for row in result) == 1
    assert result[1]['fusion_geometry_score'] == .6
    assert result[1]['fusion_fingerprint_score'] == 1
    assert result[1]['fusion_score'] == pytest.approx(.8)
    assert geom_score.call_args.kwargs['details_for_best_only'] is False


@pytest.mark.parametrize('which', ['geometry', 'fingerprint', 'both'])
def test_nonfinite_component_scores_cannot_create_output(which):
    model = GeometryFingerprintFusionModel(geometry(), fingerprint())
    gs = np.full(120, .5); fs = np.full(360, .8)
    if which in ('geometry', 'both'): gs[:] = -np.inf
    if which in ('fingerprint', 'both'): fs[:] = np.nan
    with patch.object(SrpPhatModel, 'score', return_value=(gs, [{}]*120)):
        with patch.object(model.fingerprint, 'score', return_value=(fs, [{}]*360)):
            scores, details = model.score(*observation(), nfft=2048, sample_rate=16000, details_for_best_only=True)
    assert np.all(np.isneginf(scores)) and not np.any(np.isnan(scores))
    assert details == [None]*120


def test_no_supported_pairs_or_nonfinite_audio():
    model = GeometryFingerprintFusionModel(geometry(), fingerprint())
    power = np.zeros((1025,3)); cross = np.zeros((3,1025), complex)
    scores, details = model.score(power, cross, power, nfft=2048, sample_rate=16000)
    assert np.all(np.isneginf(scores))
    assert all(d['fusion_score'] is None and d['effective_pair_count'] == 0 for d in details)
    power[0,0] = np.nan
    with pytest.raises(ValueError, match='finite'):
        model.score(power, cross, np.zeros_like(power), nfft=2048, sample_rate=16000)


@pytest.mark.parametrize('extra', [{'low_hz':500}, {'high_hz':3800}, {'azimuth_step_deg':1},
                                 {'frequency_consistency':'two_equal_bands_v1'}, {'schema':'bad'}])
def test_geometry_contract_is_not_silently_rewritten(extra):
    value = geometry(**extra); before = copy.deepcopy(value)
    with pytest.raises(ValueError): GeometryFingerprintFusionModel(value, fingerprint())
    assert value == before


def test_default_full_band_is_rejected():
    value = geometry(); del value['high_hz']
    with pytest.raises(ValueError, match='400-2100'):
        GeometryFingerprintFusionModel(value, fingerprint())


@pytest.mark.parametrize('field,value', [('activation_allowed', False), ('schema', 'bad'), ('nfft', 2048)])
def test_fingerprint_validation_is_preserved(field, value):
    fp = fingerprint(); fp[field] = value
    with pytest.raises(ValueError): GeometryFingerprintFusionModel(geometry(), fp)


def test_hash_binds_both_complete_models_and_policy_and_input_is_immutable():
    g, fp = geometry(), fingerprint()
    before = json.dumps([g,fp], sort_keys=True)
    model = GeometryFingerprintFusionModel(g, fp)
    identical = GeometryFingerprintFusionModel(dict(reversed(list(g.items()))), fp)
    assert model.model_sha256 == identical.model_sha256
    assert model.model_sha256 != model.geometry_model_sha256
    assert model.value['policy']['tag'] == POLICY_TAG
    original = model.model_sha256
    g['geometry_source'] = 'changed provenance'; fp['development_evidence']['predictions'] += 1
    changed_geometry = GeometryFingerprintFusionModel(g, fingerprint())
    changed_fingerprint = GeometryFingerprintFusionModel(geometry(), fp)
    assert changed_geometry.model_sha256 != original and changed_fingerprint.model_sha256 != original
    assert changed_geometry.geometry_model_sha256 != model.geometry_model_sha256
    assert changed_fingerprint.fingerprint_model_sha256 != model.fingerprint_model_sha256
    assert json.dumps([model.value['geometry'],model.value['fingerprint']], sort_keys=True) == before
    assert model.geometry_version.startswith('geometry-fingerprint-fusion-v1:')


def test_repeated_scoring_reuses_bounded_component_caches():
    model = GeometryFingerprintFusionModel(geometry(), fingerprint())
    fp = model.fingerprint
    first, _ = model.score(*observation(), nfft=2048, sample_rate=16000)
    cache = model._cache
    second, _ = model.score(*observation(), nfft=2048, sample_rate=16000)
    assert model._cache is cache and model.fingerprint is fp
    assert 0 < model.steering_cache_bytes <= MAX_STEERING_BYTES
    np.testing.assert_array_equal(first, second)
