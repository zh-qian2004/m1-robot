"""Validated empirical cross-spectrum steering model and runtime scorer."""
from __future__ import annotations

import math

import numpy as np


PAIR_NAMES = ("rear-left", "rear-right", "left-right")
PAIRS = ((0, 1), (0, 2), (1, 2))


class FingerprintModel:
    def __init__(self, value, *, require_activation=True, runtime_resolution_deg=1.0):
        if not isinstance(value, dict) or value.get("schema") != "m1-localization-steering-fingerprint/v1":
            raise ValueError("invalid steering fingerprint schema")
        if value.get("mode") != "empirical_cross_spectrum":
            raise ValueError("invalid steering fingerprint mode")
        if (value.get("sample_rate") != 16000 or value.get("channel_indices") != [0, 2, 3]
                or value.get("channel_mapping") != ["rear", "left_shoulder", "right_shoulder"]
                or value.get("nfft") != 1024):
            raise ValueError("steering fingerprint does not match the microphone stream")
        if require_activation and value.get("activation_allowed") is not True:
            raise ValueError("steering fingerprint has not been activated")
        frequencies = np.asarray(value.get("frequency_hz"), dtype=float)
        if (frequencies.ndim != 1 or not 64 <= len(frequencies) <= 256
                or not np.all(np.isfinite(frequencies)) or not np.all(np.diff(frequencies) > 0)
                or frequencies[0] < 400 or frequencies[-1] > 4000):
            raise ValueError("steering fingerprint frequencies are invalid")
        angles = np.asarray(value.get("angles_deg"), dtype=float)
        if (angles.ndim != 1 or len(angles) < 8 or len(angles) > 24
                or not np.all(np.isfinite(angles)) or np.any(angles < -180) or np.any(angles > 180)
                or len(np.unique(angles)) != len(angles) or not np.all(np.diff(angles) > 0)):
            raise ValueError("steering fingerprint angles are invalid")
        wrapped = np.mod(angles, 360)
        maximum_gap = float(np.max(np.diff(np.r_[np.sort(wrapped), np.sort(wrapped)[0] + 360])))
        if maximum_gap > 60:
            raise ValueError("steering fingerprint has insufficient circular coverage")
        evidence = value.get("development_evidence")
        if (not isinstance(evidence, dict) or evidence.get("predictions", 0) < len(angles) * 4
                or not isinstance(evidence.get("exact_rate"), (int, float))
                or evidence["exact_rate"] < 0.75):
            raise ValueError("steering fingerprint lacks development evidence")
        templates = value.get("templates")
        if not isinstance(templates, list) or len(templates) != len(angles):
            raise ValueError("steering fingerprint templates are incomplete")
        parsed = []
        for expected_angle, template in zip(angles, templates):
            if not isinstance(template, dict) or float(template.get("azimuth_deg", 999)) != expected_angle:
                raise ValueError("steering fingerprint template angle mismatch")
            pairs = template.get("pairs")
            if not isinstance(pairs, list) or len(pairs) != 3:
                raise ValueError("steering fingerprint template pair count is invalid")
            parsed_pairs = []
            for expected_name, pair in zip(PAIR_NAMES, pairs):
                if not isinstance(pair, dict) or pair.get("pair") != expected_name:
                    raise ValueError("steering fingerprint pair order is invalid")
                real = np.asarray(pair.get("phase_real"), dtype=float)
                imag = np.asarray(pair.get("phase_imag"), dtype=float)
                reliability = np.asarray(pair.get("reliability"), dtype=float)
                ratio = np.asarray(pair.get("level_ratio_db"), dtype=float)
                if any(array.shape != frequencies.shape or not np.all(np.isfinite(array))
                       for array in (real, imag, reliability, ratio)):
                    raise ValueError("steering fingerprint template arrays are invalid")
                magnitude = np.hypot(real, imag)
                if (np.any(magnitude < 0.98) or np.any(magnitude > 1.02)
                        or np.any(reliability < 0) or np.any(reliability > 1)
                        or np.any(np.abs(ratio) > 120)):
                    raise ValueError("steering fingerprint template values are out of range")
                parsed_pairs.append({"unit": (real + 1j * imag) / magnitude,
                                     "reliability": reliability, "ratio_db": ratio})
            parsed.append(parsed_pairs)
        self.value = value
        self.frequencies = frequencies
        self.angles = angles
        self.templates = parsed
        differences = np.diff(np.r_[np.sort(wrapped), np.sort(wrapped)[0] + 360])
        self.resolution_deg = float(np.median(differences))
        # Keep the persisted model resolution tied to its measured anchors,
        # while exposing a configurable denser runtime search made from
        # circular complex interpolation. The runtime step is not an accuracy
        # claim; callers report a separate score-width uncertainty.
        runtime_resolution_deg = float(runtime_resolution_deg)
        if (not math.isfinite(runtime_resolution_deg)
                or runtime_resolution_deg < 1.0 or runtime_resolution_deg > self.resolution_deg
                or not math.isclose(360.0 / runtime_resolution_deg,
                                    round(360.0 / runtime_resolution_deg))):
            raise ValueError("fingerprint runtime resolution is invalid")
        self.output_resolution_deg = runtime_resolution_deg
        self.search_angles = np.arange(-180.0, 180.0, self.output_resolution_deg)
        self._anchor_unit = np.asarray([[pair["unit"] for pair in template]
                                        for template in parsed])
        self._anchor_reliability = np.asarray([[pair["reliability"] for pair in template]
                                               for template in parsed])
        self._anchor_ratio = np.asarray([[pair["ratio_db"] for pair in template]
                                         for template in parsed])
        (self._dense_unit, self._dense_reliability,
         self._dense_ratio) = self._interpolate_templates()

    def _interpolate_templates(self):
        """Interpolate adjacent anchors without crossing phase wrap the long way."""
        wrapped = np.mod(self.angles, 360.0)
        order = np.argsort(wrapped)
        anchors = wrapped[order]
        units, reliability, ratios = [], [], []
        for angle in np.mod(self.search_angles, 360.0):
            right_position = int(np.searchsorted(anchors, angle, side="right")) % len(anchors)
            left_position = (right_position - 1) % len(anchors)
            left_angle = float(anchors[left_position])
            right_angle = float(anchors[right_position])
            unwrapped_angle = float(angle)
            if right_angle <= left_angle:
                right_angle += 360.0
            if unwrapped_angle < left_angle:
                unwrapped_angle += 360.0
            fraction = (unwrapped_angle - left_angle) / (right_angle - left_angle)
            left, right = order[left_position], order[right_position]
            left_unit, right_unit = self._anchor_unit[left], self._anchor_unit[right]
            phase_delta = np.angle(right_unit * np.conj(left_unit))
            units.append(left_unit * np.exp(1j * fraction * phase_delta))
            reliability.append((1.0 - fraction) * self._anchor_reliability[left]
                               + fraction * self._anchor_reliability[right])
            ratios.append((1.0 - fraction) * self._anchor_ratio[left]
                          + fraction * self._anchor_ratio[right])
        return np.asarray(units), np.asarray(reliability), np.asarray(ratios)

    def sector_for(self, azimuth):
        distance = np.abs((self.angles - float(azimuth) + 180.0) % 360.0 - 180.0)
        return float(self.angles[int(np.argmin(distance))])

    def score(self, power, cross, noise_power, *, nfft, sample_rate, continuous=False):
        power, cross, noise_power = np.asarray(power), np.asarray(cross), np.asarray(noise_power)
        expected_bins = nfft // 2 + 1
        if power.shape != (expected_bins, 3) or cross.shape != (3, expected_bins):
            raise ValueError("runtime spectrum shape does not match fingerprint scorer")
        bins_float = self.frequencies * nfft / sample_rate
        bins = np.rint(bins_float).astype(int)
        if np.max(np.abs(bins_float - bins)) > 1e-6 or np.any(bins < 0) or np.any(bins >= expected_bins):
            raise ValueError("fingerprint frequencies do not align with runtime FFT")
        selected_power = power[bins]
        selected_noise = noise_power[bins]
        observation = []
        for pair_index, (first, second) in enumerate(PAIRS):
            selected_cross = cross[pair_index, bins]
            coherence = np.clip(np.abs(selected_cross) ** 2 /
                np.maximum(selected_power[:, first] * selected_power[:, second], 1e-30), 0, 1)
            unit = selected_cross / np.maximum(np.abs(selected_cross), 1e-30)
            gain = np.minimum(10 * np.log10(np.maximum(
                selected_power[:, first] / np.maximum(selected_noise[:, first], 1e-30), 1e-30)),
                10 * np.log10(np.maximum(
                    selected_power[:, second] / np.maximum(selected_noise[:, second], 1e-30), 1e-30)))
            reliability = np.clip((coherence - 0.1) / 0.7, 0, 1) * np.clip(gain / 12, 0, 1)
            ratio = 10 * np.log10(np.maximum(selected_power[:, first] /
                                               np.maximum(selected_power[:, second], 1e-30), 1e-30))
            observation.append({"unit": unit, "reliability": reliability,
                                "ratio_db": ratio, "coherence": coherence})
        units = self._dense_unit if continuous else self._anchor_unit
        reliability = self._dense_reliability if continuous else self._anchor_reliability
        ratios = self._dense_ratio if continuous else self._anchor_ratio
        observed_unit = np.asarray([item["unit"] for item in observation])
        observed_reliability = np.asarray([item["reliability"] for item in observation])
        observed_ratio = np.asarray([item["ratio_db"] for item in observation])
        weight = np.sqrt(observed_reliability[None, :, :] * reliability)
        support = np.sum(weight, axis=2)
        safe_support = np.maximum(support, 1e-30)
        phase = np.sum(weight * np.real(observed_unit[None, :, :] * np.conj(units)), axis=2) / safe_support
        ratio_error = np.sum(weight * np.abs(observed_ratio[None, :, :] - ratios), axis=2) / safe_support
        pair_scores = 0.85 * (phase + 1.0) / 2.0 + 0.15 * np.exp(-ratio_error / 6.0)
        pair_scores = np.where(support > 1e-9, pair_scores, 0.0)
        total_support = np.sum(support, axis=1)
        scores = np.sum(support * pair_scores, axis=1) / np.maximum(total_support, 1e-30)
        scores = np.where(total_support > 1e-9, scores, float("-inf"))
        details = [{"support": float(total_support[index]),
                    "pair_scores": [float(value) if support[index, pair] > 1e-9 else None
                                    for pair, value in enumerate(pair_scores[index])]}
                   for index in range(len(scores))]
        return scores, details
