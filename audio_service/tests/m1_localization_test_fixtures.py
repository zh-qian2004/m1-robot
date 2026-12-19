"""Shared synthetic localization data; this module is not a test suite."""
from __future__ import annotations

import numpy as np

from localization.dsp import Localizer, PAIRS
from localization.srp_phat import SCHEMA


FS = 16000
DSP_POSITIONS = np.array([[0, -0.035, 0], [0, 0.035, 0], [0, 0, 0.045]])
STREAM_POSITIONS = np.array([[-0.06, 0, 0], [0.04, 0.08, 0], [0.04, -0.08, 0]])
STREAM_OFFSETS = np.array([0, 0.4, -0.25])


def direction(azimuth, elevation):
    az, el = np.radians(azimuth), np.radians(elevation)
    return np.array([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)])


def delays_for(azimuth, elevation, positions=DSP_POSITIONS, offsets=None):
    arrivals = -positions @ direction(azimuth, elevation) * FS / 343
    if offsets is not None:
        arrivals += np.asarray(offsets)
    return arrivals


def pair_delays(arrivals):
    return [float(arrivals[first] - arrivals[second]) for first, second in PAIRS]


def coherent_pcm(arrivals, count=1024, seed=11):
    """Band-limited common source with exact fractional frequency-domain delays."""
    rng = np.random.default_rng(seed)
    length = count * 8
    spectrum = np.fft.rfft(rng.standard_normal(length))
    frequencies = np.fft.rfftfreq(length)
    spectrum[(frequencies < 350 / FS) | (frequencies > 3200 / FS)] = 0
    channels = [
        np.fft.irfft(spectrum * np.exp(-2j * np.pi * frequencies * delay), n=length)
        for delay in arrivals
    ]
    values = np.column_stack(channels)[count * 3:count * 4]
    values *= 0.12 / np.sqrt(np.mean(values ** 2))
    return values


def fingerprint_model(active=True):
    frequencies = [500 + 15.625 * index for index in range(64)]
    angles = [-180, -135, -90, -45, 0, 45, 90, 135]
    templates = []
    for angle in angles:
        pairs = []
        for pair, name in enumerate(("rear-left", "rear-right", "left-right"), 1):
            phase = np.radians(angle) * pair + np.arange(len(frequencies)) * 0.002 * pair
            pairs.append({
                "pair": name,
                "phase_real": np.cos(phase).tolist(),
                "phase_imag": np.sin(phase).tolist(),
                "reliability": [1.0] * len(frequencies),
                "level_ratio_db": [angle / 90 * pair] * len(frequencies),
            })
        templates.append({"azimuth_deg": angle, "pairs": pairs})
    return {
        "schema": "m1-localization-steering-fingerprint/v1",
        "mode": "empirical_cross_spectrum",
        "sample_rate": 16000,
        "channel_indices": [0, 2, 3],
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        "nfft": 1024,
        "frequency_hz": frequencies,
        "angles_deg": angles,
        "templates": templates,
        "activation_allowed": active,
        "development_evidence": {"predictions": 64, "exact_rate": 0.9},
    }


def srp_geometry(**overrides):
    value = {
        "schema": SCHEMA,
        "sample_rate": 16000,
        "channel_indices": [0, 2, 3],
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        "geometry_source": "synthetic test fixture, not robot measurements",
        "microphones_m": [[-.075, 0, 0], [.035, .065, 0], [.035, -.065, 0]],
        "channel_delay_samples": [0, 0, 0],
    }
    value.update(overrides)
    return value


def srp_spectra(value, azimuth, elevation=0, *, nfft=1024, gain=(1, 1, 1)):
    az, el = np.deg2rad([azimuth, elevation])
    unit = np.array([np.cos(az) * np.cos(el), np.sin(az) * np.cos(el), np.sin(el)])
    arrival_seconds = -(np.asarray(value["microphones_m"]) @ unit) / 343
    arrival_seconds += np.asarray(value["channel_delay_samples"]) / 16000
    frequencies = np.fft.rfftfreq(nfft, 1 / 16000)
    rng = np.random.default_rng(871)
    source = np.exp(1j * rng.uniform(-np.pi, np.pi, len(frequencies))) * 10
    pressure = source[:, None] * np.asarray(gain)[None, :] * np.exp(
        -2j * np.pi * frequencies[:, None] * arrival_seconds[None, :]
    )
    power = np.abs(pressure) ** 2
    noise = np.ones_like(power)
    cross = np.array([
        pressure[:, 0] * pressure[:, 1].conj(),
        pressure[:, 0] * pressure[:, 2].conj(),
        pressure[:, 1] * pressure[:, 2].conj(),
    ])
    return power + noise, cross, noise


def angle_error(first, second):
    return abs((first - second + 180) % 360 - 180)


def streaming_srp_model():
    return {
        "schema": "m1-localization-srp-geometry/v1",
        "sample_rate": 16000,
        "channel_indices": [0, 2, 3],
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        "microphones_m": STREAM_POSITIONS.tolist(),
        "channel_delay_samples": STREAM_OFFSETS.tolist(),
        "geometry_source": "synthetic test only; not robot dimensions",
        "geometry_version": "synthetic-stream-test",
        "azimuth_step_deg": 3,
        "elevation_grid_deg": [0, 10, 20, 30, 40, 50, 60],
    }


def srp_engine(profile, *, policy="two_equal_bands_v1", **model_options):
    model = srp_geometry(**model_options)
    if policy is not None:
        model["frequency_consistency"] = policy
    return Localizer({
        "noise_profile": profile,
        "frame_samples": 1024,
        "sample_rate": 16000,
        "channel_indices": [0, 2, 3],
        "spectral_smoothing_frames": 5,
        "temporal_confirmation_frames": 2,
        "min_level_dbfs": -62,
        "min_snr_db": 6,
        "calibrated": True,
        "srp_phat_model": model,
    })


def pcm_for(value, azimuth, elevation=30):
    az, el = np.deg2rad([azimuth, elevation])
    unit = [np.cos(az) * np.cos(el), np.sin(az) * np.cos(el), np.sin(el)]
    arrivals = -np.asarray(value["microphones_m"]) @ unit * 16000 / 343
    arrivals += np.asarray(value["channel_delay_samples"])
    return coherent_pcm(arrivals)


def fusion_fingerprint():
    """Adapt the schema fixture to independent analytic propagation."""
    value = fingerprint_model()
    geometry = streaming_srp_model()
    positions = np.asarray(geometry["microphones_m"])
    offsets = np.asarray(geometry["channel_delay_samples"])
    frequencies = np.asarray(value["frequency_hz"])
    elevation = np.deg2rad(30)
    for template in value["templates"]:
        azimuth = np.deg2rad(template["azimuth_deg"])
        unit = [np.cos(elevation) * np.cos(azimuth), np.cos(elevation) * np.sin(azimuth), np.sin(elevation)]
        arrivals = -(positions @ unit) / 343 + offsets / 16000
        for pair, (first, second) in zip(template["pairs"], [(0, 1), (0, 2), (1, 2)]):
            phase = -2 * np.pi * frequencies * (arrivals[first] - arrivals[second])
            pair.update(
                phase_real=np.cos(phase).tolist(),
                phase_imag=np.sin(phase).tolist(),
                level_ratio_db=[0.0] * len(frequencies),
            )
    return value


def fusion_signal(angle=90, weak=False):
    return pcm_for(streaming_srp_model(), angle, 30) * (.0045 if weak else 1)
