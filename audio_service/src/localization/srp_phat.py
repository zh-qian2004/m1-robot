"""Geometry-based, reliability-weighted SRP-PHAT azimuth scorer.

Coordinates are metres in base_link: +x forward, +y left, +z up. A positive
pair delay means the first microphone receives the signal later. Explicit
electronic channel delays are added to propagation delays, in samples.

This module scores *averaged* cross spectra. It does not declare a direction
valid, infer geometry, or certify accuracy. Callers must still gate activity,
clipping, competing azimuth peaks and temporal stability. Elevation is searched
as a nuisance parameter and maximized out; its diagnostic best value is not an
independently observable 3-D location, especially for a three-microphone array.
"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np


SCHEMA = "m1-localization-srp-geometry/v1"
PAIRS = ((0, 1), (0, 2), (1, 2))
MAX_STEERING_BYTES = 32 * 1024 * 1024


def _number(value, name, low, high):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        raise ValueError(f"{name} must be finite and between {low} and {high}")
    return float(value)


def _array(value, name, shape):
    try:
        raw = np.asarray(value)
        if raw.dtype.kind not in "ifu":
            raise ValueError
        result = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must contain finite numbers with shape {shape}") from None
    if result.shape != shape or not np.all(np.isfinite(result)):
        raise ValueError(f"{name} must contain finite numbers with shape {shape}")
    return result


class SrpPhatModel:
    """Validated geometry and a cached SRP steering matrix.

    Required JSON fields: schema, sample_rate=16000, channel_indices=[0,2,3],
    channel_mapping=[rear,left_shoulder,right_shoulder], microphones_m (3x3),
    channel_delay_samples (3), and a nonempty geometry_source provenance string.
    Coordinates must be measured or explicitly identified as experimental;
    this class never substitutes an assumed robot geometry.

    Optional fields: azimuth_step_deg (default 3), elevation_grid_deg (default
    0,10,...,60), sound_speed_m_s (343), low_hz/high_hz (400/3800),
    min_pair_support (12 effective frequency bins), min_active_pairs (2 or 3),
    geometry_version, and frequency_consistency (off or two_equal_bands_v1).
    Search step is not a claim about angular accuracy. The optional consistency
    policy only supplies veto evidence; it does not change full-band scores.

    ``score`` returns one score in [-1,1] per azimuth, or all -inf if fewer than
    min_active_pairs provide enough support. Frequency/pair reliability weights
    are observation-dependent but identical for all candidate directions.
    """

    def __init__(self, value):
        if not isinstance(value, dict) or value.get("schema") != SCHEMA:
            raise ValueError("invalid SRP geometry schema")
        if (value.get("sample_rate") != 16000
                or value.get("channel_indices") != [0, 2, 3]
                or value.get("channel_mapping") != ["rear", "left_shoulder", "right_shoulder"]):
            raise ValueError("SRP geometry does not match the microphone stream")
        if value.get("coordinate_frame", "base_link") != "base_link":
            raise ValueError("SRP geometry coordinates must use base_link")
        if not isinstance(value.get("geometry_source"), str) or not value["geometry_source"].strip():
            raise ValueError("geometry_source must describe where the coordinates came from")
        positions = _array(value.get("microphones_m"), "microphones_m", (3, 3))
        delays = _array(value.get("channel_delay_samples"), "channel_delay_samples", (3,))
        if np.max(np.abs(delays)) > 32:
            raise ValueError("channel_delay_samples must be within +/-32 samples")
        relative = positions - positions[0]
        baselines = np.array([relative[j] - relative[i] for i, j in PAIRS])
        distances = np.linalg.norm(baselines, axis=1)
        if np.min(distances) < 0.015 or np.max(distances) > 0.5:
            raise ValueError("microphone spacing must be within 1.5-50 cm")
        singular = np.linalg.svd(relative[1:], compute_uv=False)
        if singular[1] < 0.02 * singular[0]:
            raise ValueError("microphone geometry is collinear or nearly collinear")
        self.sample_rate = 16000
        self.sound_speed = _number(value.get("sound_speed_m_s", 343), "sound_speed_m_s", 300, 380)
        self.low_hz = _number(value.get("low_hz", 400), "low_hz", 100, 4000)
        self.high_hz = _number(value.get("high_hz", 3800), "high_hz", 100, 7900)
        if self.high_hz <= self.low_hz:
            raise ValueError("high_hz must be greater than low_hz")
        self.output_resolution_deg = _number(value.get("azimuth_step_deg", 3), "azimuth_step_deg", 0.5, 30)
        angle_count = round(360 / self.output_resolution_deg)
        if not math.isclose(angle_count * self.output_resolution_deg, 360, abs_tol=1e-8):
            raise ValueError("azimuth_step_deg must divide 360 degrees")
        elevation_value = value.get("elevation_grid_deg", [0, 10, 20, 30, 40, 50, 60])
        if not isinstance(elevation_value, list) or not 1 <= len(elevation_value) <= 37:
            raise ValueError("elevation_grid_deg must contain 1-37 ordered angles")
        self.elevations = _array(elevation_value, "elevation_grid_deg", (len(elevation_value),))
        if (np.any(np.abs(self.elevations) > 80)
                or not np.all(np.diff(self.elevations) > 0)):
            raise ValueError("elevation_grid_deg must be unique, increasing, and within +/-80 degrees")
        self.min_pair_support = _number(value.get("min_pair_support", 12), "min_pair_support", 2, 1000)
        self.min_active_pairs = value.get("min_active_pairs", 2)
        if type(self.min_active_pairs) is not int or self.min_active_pairs not in (2, 3):
            raise ValueError("min_active_pairs must be 2 or 3")
        self.consistency_mode = value.get("frequency_consistency", "off")
        if self.consistency_mode not in ("off", "two_equal_bands_v1"):
            raise ValueError("frequency_consistency must be off or two_equal_bands_v1")
        try:
            encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("SRP geometry must be finite JSON data") from None
        self.value = json.loads(encoded)
        self.model_sha256 = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        self.geometry_version = value.get("geometry_version", "srp-geometry-" + self.model_sha256[:16])
        if not isinstance(self.geometry_version, str) or not self.geometry_version.strip():
            raise ValueError("geometry_version must be a nonempty string")
        self.search_angles = np.arange(angle_count, dtype=float) * self.output_resolution_deg - 180
        azimuth = np.deg2rad(self.search_angles[:, None])
        elevation = np.deg2rad(self.elevations[None, :])
        directions = np.stack(np.broadcast_arrays(np.cos(azimuth) * np.cos(elevation),
                                                  np.sin(azimuth) * np.cos(elevation),
                                                  np.sin(elevation)), axis=-1)
        pair_bias = np.array([delays[i] - delays[j] for i, j in PAIRS])
        # tau_ij = (r_j-r_i).u/c + electronic_i-electronic_j.
        self._candidate_delays = directions @ baselines.T * self.sample_rate / self.sound_speed + pair_bias
        self._cache = None
        self._subband_cache = None
        self._neighborhood_cache = None
        self.steering_cache_bytes = 0

    def _steering(self, nfft):
        if self._cache is not None and self._cache[0] == nfft:
            return self._cache[1:]
        frequencies = np.fft.rfftfreq(nfft, 1 / self.sample_rate)
        bins = np.flatnonzero((frequencies >= self.low_hz) & (frequencies <= self.high_hz))
        if len(bins) < self.min_pair_support:
            raise ValueError("FFT has insufficient frequency bins for min_pair_support")
        delays = self._candidate_delays.reshape(-1, 3)
        cache_bytes = len(delays) * 3 * len(bins) * np.dtype(np.complex64).itemsize
        # Guard mode retains the full matrix plus contiguous half-band copies.
        # Bound the total retained steering memory, not just the full matrix.
        retained_bytes = cache_bytes * (2 if self.consistency_mode == "two_equal_bands_v1" else 1)
        if retained_bytes > MAX_STEERING_BYTES:
            raise ValueError("SRP grid/FFT exceeds the 32 MiB steering cache limit; use a coarser grid")
        # Release both old FFT caches before allocating their replacements.
        self._cache = None
        self._subband_cache = None
        self.steering_cache_bytes = 0
        # Cache one FFT only. Per-pair construction limits temporary allocation.
        steering = np.empty((3, len(delays), len(bins)), dtype=np.complex64)
        phase = 2 * np.pi * frequencies[bins] / self.sample_rate
        for pair in range(3):
            steering[pair] = np.exp(1j * delays[:, pair, None] * phase)
        if self.consistency_mode == "two_equal_bands_v1":
            midpoint = (self.low_hz + self.high_hz) / 2
            split = int(np.searchsorted(frequencies[bins], midpoint, side="left"))
            bands = []
            for low, high, selected in ((self.low_hz, midpoint, slice(0, split)),
                                       (midpoint, self.high_hz, slice(split, len(bins)))):
                # Boolean column selection formerly made an F-contiguous copy
                # on every call. Preserve that layout/BLAS reduction ordering,
                # but allocate once per FFT rather than once per audio frame.
                matrices = tuple(np.asfortranarray(steering[pair, :, selected])
                                 for pair in range(3))
                bands.append((low, high, selected, matrices))
            self._subband_cache = tuple(bands)
        self._cache = (nfft, bins, steering)
        self.steering_cache_bytes = retained_bytes
        return bins, steering

    def _subband_evidence(self, weights, unit, steering, bins, nfft, peak_separation_deg, candidate_indices=None):
        """Separate directional evidence, not another set of output candidates.

        Disjoint equal-width halves are fixed by the configured frequency band.
        This does not infer the direct path or determine why bands disagree.
        Each band's elevation is independently maximized out, since the public
        observation is azimuth only. The caller may veto, never redirect, a peak.
        """
        candidate_indices = list(range(len(self.search_angles))) if candidate_indices is None else list(candidate_indices)
        result = [[] for _ in candidate_indices]
        if self._neighborhood_cache is None or self._neighborhood_cache[0] != peak_separation_deg:
            distance = np.abs((self.search_angles[:, None]-self.search_angles[None, :]+180) % 360-180)
            near = distance < peak_separation_deg
            far = distance >= peak_separation_deg
            if not np.all(np.any(far, axis=1)):
                raise ValueError("peak_separation_deg leaves no competing grid direction")
            # Retain only the most recently requested neighborhood, so callers
            # varying the separation cannot grow this cache without bound.
            self._neighborhood_cache = (peak_separation_deg, near, far)
        _, near, far = self._neighborhood_cache
        for low, high, selected, matrices in self._subband_cache:
            band_weights = weights[:, selected].copy()
            pair_support = band_weights.sum(axis=1)
            active = pair_support >= self.min_pair_support
            band_weights[~active] = 0
            count = int(active.sum())
            support = float(pair_support[active].sum())
            common = {"band_hz": [low, high], "effective_pair_count": count,
                      "support": support, "supported": count >= self.min_active_pairs}
            if count < self.min_active_pairs:
                for row in result:
                    row.append({**common, "best_azimuth_deg": None, "best_score": None,
                                "candidate_score": None, "score_loss": None,
                                "near_score": None, "competing_score": None,
                                "competing_azimuth_deg": None, "conflict_margin": None})
                continue
            flat_scores = np.zeros(len(self.search_angles) * len(self.elevations))
            weighted = (band_weights * unit[:, selected]).astype(np.complex64)
            for pair in range(3):
                if active[pair]:
                    flat_scores += (matrices[pair] @ weighted[pair]).real
            scores = np.clip(flat_scores / support, -1, 1).reshape(
                len(self.search_angles), len(self.elevations)).max(axis=1)
            best = int(np.argmax(scores))
            near_scores = np.where(near[candidate_indices], scores[None, :], -np.inf).max(axis=1)
            competitors = np.argmax(np.where(far[candidate_indices], scores[None, :], -np.inf), axis=1)
            for selected_index, (index, row) in enumerate(zip(candidate_indices, result)):
                near_score = float(near_scores[selected_index])
                competing = int(competitors[selected_index])
                row.append({**common, "best_azimuth_deg": float(self.search_angles[best]),
                            "best_score": float(scores[best]), "candidate_score": float(scores[index]),
                            "score_loss": float(scores[best] - scores[index]),
                            "near_score": near_score, "competing_score": float(scores[competing]),
                            "competing_azimuth_deg": float(self.search_angles[competing]),
                            "conflict_margin": float(scores[competing]-near_score)})
        return result

    def score(self, power, cross, noise_power, *, nfft, sample_rate, peak_separation_deg=25.0,
              details_for_best_only=False):
        """Score averaged spectra without modifying them or keeping audio history.

        power/noise_power have shape (nfft//2+1, 3); cross has shape (3, bins)
        in pair order (0,1), (0,2), (1,2), with cross_ij=X_i*conj(X_j).
        details contain support, effective_pair_count, pair_scores,
        candidate_elevation_deg and candidate_delays_samples for each azimuth.
        With frequency_consistency enabled, subband_evidence contains each
        disjoint band's support and near/far scores. peak_separation_deg defines
        the same azimuth neighborhood as the caller's competing-peak check.
        A diagnostic elevation maximum is never a validated elevation estimate.
        Streaming callers may request only the full-band winner's diagnostics;
        other detail entries are then None. All direction scores are unchanged.
        """
        if type(nfft) is not int or not 128 <= nfft <= 4096 or nfft & (nfft - 1):
            raise ValueError("nfft must be a power of two from 128 through 4096")
        if sample_rate != self.sample_rate:
            raise ValueError("sample_rate does not match SRP geometry")
        shape = (nfft // 2 + 1, 3)
        power = _array(power, "power", shape)
        noise_power = _array(noise_power, "noise_power", shape)
        if np.any(power < 0) or np.any(noise_power < 0):
            raise ValueError("power and noise_power must be nonnegative")
        try:
            cross = np.asarray(cross, dtype=np.complex128)
        except (TypeError, ValueError):
            raise ValueError("cross must be finite complex spectra") from None
        if cross.shape != (3, shape[0]) or not np.all(np.isfinite(cross)):
            raise ValueError("cross must have shape (3, nfft//2+1) and be finite")
        bins, steering = self._steering(nfft)
        selected_power, selected_noise = power[bins], noise_power[bins]
        channel_reliability = np.clip(1 - selected_noise / np.maximum(selected_power, 1e-30), 0, 1)
        observed_cross = cross[:, bins]
        magnitude = np.abs(observed_cross)
        denominator = np.array([np.sqrt(selected_power[:, i]) * np.sqrt(selected_power[:, j])
                                for i, j in PAIRS])
        if (not np.all(np.isfinite(magnitude))
                or np.any(magnitude > denominator * 1.001 + 1e-30)):
            raise ValueError("cross spectrum violates the power/coherence bound")
        coherence = np.minimum(magnitude / np.maximum(denominator, 1e-30), 1) ** 2
        weights = np.array([np.sqrt(channel_reliability[:, i] * channel_reliability[:, j])
                            for i, j in PAIRS])
        weights *= np.clip((coherence - 0.1) / 0.8, 0, 1)
        weights *= magnitude > 1e-30
        pair_support = weights.sum(axis=1)
        active = pair_support >= self.min_pair_support
        weights[~active] = 0
        support = float(pair_support[active].sum())
        active_count = int(active.sum())
        if active_count < self.min_active_pairs:
            details = [{"support": support, "effective_pair_count": active_count,
                        "pair_scores": [None, None, None], "candidate_elevation_deg": None,
                        "candidate_delays_samples": None} for _ in self.search_angles]
            return np.full(len(self.search_angles), -np.inf), details
        unit = observed_cross / np.maximum(magnitude, 1e-30)
        weighted = (weights * unit).astype(np.complex64)
        pair_scores = np.zeros((len(self.search_angles) * len(self.elevations), 3))
        for pair in range(3):
            if active[pair]:
                pair_scores[:, pair] = (steering[pair] @ weighted[pair]).real / pair_support[pair]
        pair_scores = np.clip(pair_scores, -1, 1)
        scores = pair_scores @ np.where(active, pair_support, 0) / support
        scores = scores.reshape(len(self.search_angles), len(self.elevations))
        best_elevations = np.argmax(scores, axis=1)
        pair_scores = pair_scores.reshape(len(self.search_angles), len(self.elevations), 3)
        azimuth_scores = scores[np.arange(len(scores)), best_elevations]
        indices = [int(np.argmax(azimuth_scores))] if details_for_best_only else list(range(len(scores)))
        details = [None] * len(scores)
        for index in indices:
            elevation = best_elevations[index]
            details[index] = {"support": support, "effective_pair_count": active_count,
                    "pair_scores": [float(pair_scores[index, elevation, pair]) if active[pair] else None
                                    for pair in range(3)],
                    "candidate_elevation_deg": float(self.elevations[elevation]),
                    "candidate_delays_samples": self._candidate_delays[index, elevation].tolist()}
        if self.consistency_mode == "two_equal_bands_v1":
            separation = _number(peak_separation_deg, "peak_separation_deg", 0.5, 180)
            evidence = self._subband_evidence(weights, unit, steering, bins, nfft, separation, indices)
            for index, bands in zip(indices, evidence):
                details[index]["subband_evidence"] = bands
        return azimuth_scores, details
