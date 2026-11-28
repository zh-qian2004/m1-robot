"""Fit a horizontal three-microphone geometry from labelled TDOA observations."""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np


PAIRS = ((0, 1), (0, 2), (1, 2))


def _finite_vector(value, size):
    try:
        result = np.asarray(value, dtype=float)
    except (TypeError, ValueError):
        return None
    return result if result.shape == (size,) and np.all(np.isfinite(result)) else None


def _circular_coverage(angles):
    values = np.sort(np.mod(np.asarray(angles, dtype=float), 360.0))
    gaps = np.diff(np.r_[values, values[0] + 360.0])
    return float(np.max(gaps))


def _robust_fit(matrix, values, base_weights, iterations=12):
    weights = np.asarray(base_weights, dtype=float)
    solution = np.linalg.lstsq(matrix * np.sqrt(weights)[:, None],
                               values * np.sqrt(weights), rcond=None)[0]
    for _ in range(iterations):
        residual = values - matrix @ solution
        centre = float(np.median(residual))
        sigma = max(1e-4, 1.4826 * float(np.median(np.abs(residual-centre))))
        huber = np.minimum(1.0, 1.345*sigma/np.maximum(np.abs(residual-centre), 1e-9))
        combined = weights*huber
        replacement = np.linalg.lstsq(matrix * np.sqrt(combined)[:, None],
                                       values * np.sqrt(combined), rcond=None)[0]
        if np.max(np.abs(replacement-solution)) < 1e-9:
            solution = replacement
            break
        solution = replacement
    return solution


def fit_geometry_model(templates, *, sample_rate=16000, sound_speed_m_s=343.0):
    """Return a geometry-v2 model using rear/raw0 as the relative origin.

    Selected channel order is [raw0 rear, raw2 left, raw3 right].  Each template
    supplies a known robot-relative azimuth and the three pair delays in the
    Localizer pair order.  Absolute translation and a common channel delay are
    unobservable, so microphone zero is fixed at the origin with zero delay.
    """
    if not isinstance(templates, list):
        raise ValueError("geometry calibration templates must be a list")
    observations = []
    seen = set()
    for item in templates:
        if not isinstance(item, dict):
            raise ValueError("geometry calibration template must be an object")
        angle = item.get("azimuth_deg")
        delays = _finite_vector(item.get("delays_samples"), 3)
        mad = _finite_vector(item.get("tdoa_mad_samples", [0.5]*3), 3)
        frames = item.get("accepted_frames", 1)
        if (not isinstance(angle, (int, float)) or not math.isfinite(angle)
                or not -180 <= angle <= 180 or delays is None or mad is None
                or np.any(mad < 0) or not isinstance(frames, int) or isinstance(frames, bool)
                or frames < 1):
            raise ValueError("geometry calibration template contains invalid values")
        key = round(float(angle), 6)
        if key in seen:
            raise ValueError("geometry calibration angles must be unique")
        seen.add(key)
        observations.append((float(angle), delays, mad, frames))
    if len(observations) < 8:
        raise ValueError("geometry calibration requires at least eight distinct directions")
    if _circular_coverage([item[0] for item in observations]) > 90.0 + 1e-6:
        raise ValueError("geometry calibration must cover the full circle with no gap over 90 degrees")

    scale = float(sample_rate)/float(sound_speed_m_s)
    rows, values, weights, pair_ids = [], [], [], []
    for angle, delays, mad, frames in observations:
        radians = math.radians(angle)
        basis = np.array([scale*math.cos(radians), scale*math.sin(radians), -1.0])
        # Unknown vector is [left x,y,delay, right x,y,delay].
        pair_rows = (np.r_[basis, np.zeros(3)],
                     np.r_[np.zeros(3), basis],
                     np.r_[-basis, basis])
        for pair, row in enumerate(pair_rows):
            rows.append(row)
            values.append(delays[pair])
            weights.append(min(frames, 100)/max(float(mad[pair]), 0.1)**2)
            pair_ids.append(pair)
    matrix = np.asarray(rows, dtype=float)
    target = np.asarray(values, dtype=float)
    base_weights = np.asarray(weights, dtype=float)
    if np.linalg.matrix_rank(matrix, tol=1e-8) < 6:
        raise ValueError("geometry calibration directions do not identify a two-dimensional array")
    solution = _robust_fit(matrix, target, base_weights)
    left = solution[:3]
    right = solution[3:]
    positions = np.array([[0.0, 0.0, 0.0], [left[0], left[1], 0.0],
                          [right[0], right[1], 0.0]])
    channel_delays = np.array([0.0, left[2], right[2]])
    distances = [float(np.linalg.norm(positions[i]-positions[j])) for i, j in PAIRS]
    if np.linalg.matrix_rank(positions[1:, :2], tol=1e-5) < 2:
        raise ValueError("fitted microphone geometry is degenerate")
    if min(distances) < 0.015 or max(distances) > 0.5:
        raise ValueError("fitted microphone spacing is outside the plausible 1.5-50 cm range")
    if left[1] <= 0.005 or right[1] >= -0.005:
        raise ValueError("fitted left/right microphone sides conflict with channel mapping [rear,left,right]")
    if np.max(np.abs(channel_delays)) > 32:
        raise ValueError("fitted fixed channel delay exceeds 32 samples")

    residual = target - matrix @ solution
    pair_mad = []
    pair_residual = []
    for pair in range(3):
        selected = residual[np.asarray(pair_ids) == pair]
        pair_residual.append(float(np.median(np.abs(selected))))
        pair_mad.append(float(np.median([item[2][pair] for item in observations])))
    raw_pair_weights = 1.0/(np.asarray(pair_mad)+np.asarray(pair_residual)+0.1)
    pair_weights = np.clip(raw_pair_weights/np.mean(raw_pair_weights), 0.35, 1.5)
    pair_weights /= np.mean(pair_weights)

    geometry = {
        "microphones_m": np.round(positions, 7).tolist(),
        "channel_delay_samples": np.round(channel_delays, 7).tolist(),
        "pair_weights": np.round(pair_weights, 7).tolist(),
    }
    digest = hashlib.sha256(json.dumps(geometry, sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()[:16]
    return {
        "schema": "m1-localization-calibration/v2",
        "mode": "geometry_2d",
        "sample_rate": int(sample_rate),
        "channel_indices": [0, 2, 3],
        "coordinate_frame": "base_link",
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        **geometry,
        "estimate_elevation": False,
        "azimuth_range_deg": [-180, 180],
        "azimuth_step_deg": 2.0,
        "geometry_version": "m1-effective-array-" + digest,
        "fit": {
            "directions_used": len(observations),
            "frames_used": int(sum(item[3] for item in observations)),
            "maximum_angular_gap_deg": round(_circular_coverage([item[0] for item in observations]), 4),
            "residual_median_samples": round(float(np.median(np.abs(residual))), 6),
            "residual_p90_samples": round(float(np.percentile(np.abs(residual), 90)), 6),
            "pair_residual_median_samples": np.round(pair_residual, 6).tolist(),
            "pair_input_mad_samples": np.round(pair_mad, 6).tolist(),
            "accuracy_verified": False,
        },
    }
