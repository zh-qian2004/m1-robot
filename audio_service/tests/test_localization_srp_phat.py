"""Independent analytic propagation checks; no microphone, model fit or hardware."""
import copy

import numpy as np
import pytest

from localization.srp_phat import SCHEMA, SrpPhatModel


def geometry(**overrides):
    value = {"schema": SCHEMA, "sample_rate": 16000,
             "channel_indices": [0, 2, 3],
             "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
             "geometry_source": "synthetic test fixture, not robot measurements",
             "microphones_m": [[-.075, 0, 0], [.035, .065, 0], [.035, -.065, 0]],
             "channel_delay_samples": [0, 0, 0]}
    value.update(overrides)
    return value


def spectra(value, azimuth, elevation=0, *, nfft=1024, gain=(1, 1, 1)):
    # Generate the pressure at each microphone from a plane-wave arrival time,
    # independently of the scorer's pair delays or steering matrix.
    az, el = np.deg2rad([azimuth, elevation])
    direction = np.array([np.cos(az) * np.cos(el), np.sin(az) * np.cos(el), np.sin(el)])
    arrival_seconds = -(np.asarray(value["microphones_m"]) @ direction) / 343
    arrival_seconds += np.asarray(value["channel_delay_samples"]) / 16000
    frequencies = np.fft.rfftfreq(nfft, 1 / 16000)
    rng = np.random.default_rng(871)
    source = np.exp(1j * rng.uniform(-np.pi, np.pi, len(frequencies))) * 10
    pressure = source[:, None] * np.asarray(gain)[None, :] * np.exp(
        -2j * np.pi * frequencies[:, None] * arrival_seconds[None, :])
    power = np.abs(pressure) ** 2
    # Ensemble cross spectra of a source plus independent background noise.
    noise = np.ones_like(power)
    cross = np.array([pressure[:, 0] * pressure[:, 1].conj(),
                      pressure[:, 0] * pressure[:, 2].conj(),
                      pressure[:, 1] * pressure[:, 2].conj()])
    return power + noise, cross, noise


def error(first, second):
    return abs((first - second + 180) % 360 - 180)


@pytest.mark.parametrize("azimuth", [-180, -177, -135, -90, -45, 0, 45, 90, 135, 177, 180])
def test_sign_and_full_circle(azimuth):
    value = geometry()
    model = SrpPhatModel(value)
    scores, details = model.score(*spectra(value, azimuth), nfft=1024, sample_rate=16000)
    best = int(np.argmax(scores))
    assert error(model.search_angles[best], azimuth) < .01
    assert scores[best] > .99
    assert details[best]["effective_pair_count"] == 3
    assert len(model.search_angles) == 120
    assert model.search_angles[0] == -180 and model.search_angles[-1] == 177


@pytest.mark.parametrize("azimuth,elevation", [(33, 40), (-84, 60), (174, 30)])
def test_high_source_keeps_horizontal_bearing(azimuth, elevation):
    value = geometry()
    model = SrpPhatModel(value)
    scores, details = model.score(*spectra(value, azimuth, elevation), nfft=1024, sample_rate=16000)
    best = int(np.argmax(scores))
    assert error(model.search_angles[best], azimuth) < .01
    assert details[best]["candidate_elevation_deg"] == elevation
    # Diagnostic candidate only; scorer deliberately does not claim valid 3-D.
    assert "elevation_deg" not in details[best]
    assert "valid" not in details[best]


def test_electronic_delay_sign_is_applied_once():
    value = geometry(channel_delay_samples=[1.25, -2.5, 0.75])
    model = SrpPhatModel(value)
    scores, _ = model.score(*spectra(value, -36, 20), nfft=1024, sample_rate=16000)
    assert error(model.search_angles[np.argmax(scores)], -36) < .01
    incorrect = SrpPhatModel(geometry(channel_delay_samples=[0, 0, 0]))
    other, _ = incorrect.score(*spectra(value, -36, 20), nfft=1024, sample_rate=16000)
    assert other.max() < scores.max() - .1


def test_translation_and_common_delay_do_not_change_bearing():
    original = geometry()
    shifted = geometry(microphones_m=(np.asarray(original["microphones_m"]) + [1.2, -2.5, .4]).tolist(),
                       channel_delay_samples=[4, 4, 4])
    first = SrpPhatModel(original)
    second = SrpPhatModel(shifted)
    observation = spectra(original, 42, 30)
    a, _ = first.score(*observation, nfft=1024, sample_rate=16000)
    b, _ = second.score(*observation, nfft=1024, sample_rate=16000)
    np.testing.assert_allclose(a, b, atol=1e-6)


def test_gain_difference_does_not_create_level_template_bias():
    value = geometry()
    model = SrpPhatModel(value)
    scores, details = model.score(*spectra(value, 51, 10, gain=(.3, 1.5, .6)),
                                 nfft=1024, sample_rate=16000)
    assert error(model.search_angles[np.argmax(scores)], 51) < .01
    assert all(item["support"] == details[0]["support"] for item in details)


@pytest.mark.parametrize("kind", ["silence", "uncorrelated", "one_channel_missing", "tone"])
def test_no_direction_without_two_supported_pairs(kind):
    value = geometry()
    observation = list(spectra(value, 30))
    power, cross, noise = observation
    if kind == "silence":
        power[:] = 0
        noise[:] = 0
        cross[:] = 0
    elif kind == "uncorrelated":
        cross[:] = 0
    elif kind == "one_channel_missing":
        power[:, 0] = noise[:, 0]
        cross[:2] = 0
    else:
        cross[:, :64] = 0
        cross[:, 65:] = 0
    scores, details = SrpPhatModel(value).score(*observation, nfft=1024, sample_rate=16000)
    assert np.all(np.isneginf(scores))
    assert all(item["effective_pair_count"] < 2 for item in details)
    assert all(item["candidate_elevation_deg"] is None for item in details)


def test_one_unreliable_pair_does_not_dominate_other_two():
    value = geometry()
    observation = list(spectra(value, 69, 30))
    observation[1][0] *= .1  # Low ensemble coherence, not a different loudness.
    model = SrpPhatModel(value)
    scores, details = model.score(*observation, nfft=1024, sample_rate=16000)
    best = int(np.argmax(scores))
    assert error(model.search_angles[best], 69) < .01
    assert details[best]["effective_pair_count"] == 2
    assert details[best]["pair_scores"][0] is None


def test_strict_three_pair_mode_rejects_bad_pair():
    value = geometry(min_active_pairs=3)
    observation = list(spectra(value, 69))
    observation[1][0] = 0
    scores, _ = SrpPhatModel(value).score(*observation, nfft=1024, sample_rate=16000)
    assert np.all(np.isneginf(scores))


@pytest.mark.parametrize("field,bad", [
    ("schema", "unknown"), ("sample_rate", 48000), ("channel_indices", [0, 1, 2]),
    ("channel_mapping", ["left", "rear", "right"]), ("geometry_source", " "),
    ("microphones_m", None), ("microphones_m", [[0, 0, 0], [.1, 0, 0], [.2, 0, 0]]),
    ("microphones_m", [[0, 0, 0], [.001, 0, 0], [0, .1, 0]]),
    ("microphones_m", [[0, 0, 0], [1, 0, 0], [0, 1, 0]]),
    ("microphones_m", [[0, 0, 0], [float("nan"), .1, 0], [.1, 0, 0]]),
    ("channel_delay_samples", None), ("channel_delay_samples", [0, 0, 33]),
    ("azimuth_step_deg", 7), ("azimuth_step_deg", float("nan")),
    ("elevation_grid_deg", []), ("elevation_grid_deg", [20, 10]),
    ("elevation_grid_deg", [0, 0]), ("elevation_grid_deg", [90]),
    ("min_active_pairs", 1), ("min_active_pairs", True),
    ("min_pair_support", 0), ("coordinate_frame", "camera"),
])
def test_invalid_geometry_fails_explicitly(field, bad):
    with pytest.raises(ValueError):
        SrpPhatModel(geometry(**{field: bad}))


def test_no_fabricated_geometry_or_delay_defaults():
    for field in ["microphones_m", "channel_delay_samples", "geometry_source"]:
        value = geometry()
        del value[field]
        with pytest.raises(ValueError):
            SrpPhatModel(value)


@pytest.mark.parametrize("which", ["power_nan", "cross_nan", "noise_negative", "shape", "coherence"])
def test_invalid_spectra_are_rejected(which):
    value = geometry()
    observation = list(spectra(value, 30))
    if which == "power_nan":
        observation[0][0, 0] = np.nan
    elif which == "cross_nan":
        observation[1][0, 0] = complex(0, np.nan)
    elif which == "noise_negative":
        observation[2][0, 0] = -1
    elif which == "shape":
        observation[1] = observation[1].T
    else:
        observation[1] *= 2
    with pytest.raises(ValueError):
        SrpPhatModel(value).score(*observation, nfft=1024, sample_rate=16000)


def test_model_and_observation_are_not_mutated_and_cache_is_replaced():
    value = geometry()
    saved = copy.deepcopy(value)
    model = SrpPhatModel(value)
    observation = spectra(value, -18, 20)
    copies = [array.copy() for array in observation]
    first, _ = model.score(*observation, nfft=1024, sample_rate=16000)
    cache = model._cache
    second, _ = model.score(*observation, nfft=1024, sample_rate=16000)
    assert model._cache is cache
    np.testing.assert_array_equal(first, second)
    model.score(*spectra(value, -18, 20, nfft=2048), nfft=2048, sample_rate=16000)
    assert model._cache is not cache and model._cache[0] == 2048
    assert model._cache[2].nbytes <= 32 * 1024 * 1024
    for original, actual in zip(copies, observation):
        np.testing.assert_array_equal(original, actual)
    assert value == saved
    assert len(model.model_sha256) == 64
    assert SrpPhatModel(saved).model_sha256 == model.model_sha256


def test_excessive_grid_memory_is_rejected_before_allocation():
    value = geometry(azimuth_step_deg=.5, elevation_grid_deg=list(range(-80, 81, 5)))
    with pytest.raises(ValueError, match="cache limit"):
        SrpPhatModel(value).score(*spectra(value, 0), nfft=1024, sample_rate=16000)


@pytest.mark.parametrize("nfft,rate", [(1023, 16000), (1024, 48000), (8192, 16000), (True, 16000)])
def test_stream_metadata_is_checked(nfft, rate):
    with pytest.raises(ValueError):
        SrpPhatModel(geometry()).score(*spectra(geometry(), 0), nfft=nfft, sample_rate=rate)
