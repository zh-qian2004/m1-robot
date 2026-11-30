"""Validation and scoring tests for the 360-degree steering fingerprint."""
import copy
import sys
import unittest
from pathlib import Path

import numpy as np


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.fingerprint import FingerprintModel


def model(active=True):
    frequencies = [500 + 15.625 * index for index in range(64)]
    angles = [-180, -135, -90, -45, 0, 45, 90, 135]
    templates = []
    for angle in angles:
        pairs = []
        for pair, name in enumerate(("rear-left", "rear-right", "left-right"), 1):
            phase = np.radians(angle) * pair + np.arange(len(frequencies)) * 0.002 * pair
            pairs.append({"pair": name,
                          "phase_real": np.cos(phase).tolist(),
                          "phase_imag": np.sin(phase).tolist(),
                          "reliability": [1.0] * len(frequencies),
                          "level_ratio_db": [angle / 90 * pair] * len(frequencies)})
        templates.append({"azimuth_deg": angle, "pairs": pairs})
    return {"schema": "m1-localization-steering-fingerprint/v1",
            "mode": "empirical_cross_spectrum", "sample_rate": 16000,
            "channel_indices": [0, 2, 3],
            "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
            "nfft": 1024, "frequency_hz": frequencies, "angles_deg": angles,
            "templates": templates, "activation_allowed": active,
            "development_evidence": {"predictions": 64, "exact_rate": 0.9}}


class FingerprintModelTest(unittest.TestCase):
    def test_unactivated_model_is_candidate_only(self):
        value = model(False)
        with self.assertRaisesRegex(ValueError, "not been activated"):
            FingerprintModel(value)
        self.assertEqual(len(FingerprintModel(value, require_activation=False).angles), 8)

    def test_runtime_spectrum_selects_matching_template(self):
        value = model()
        parsed = FingerprintModel(value)
        target = 5
        bins = np.rint(parsed.frequencies * 2048 / 16000).astype(int)
        power = np.full((1025, 3), 100.0)
        noise = np.ones((1025, 3))
        cross = np.zeros((3, 1025), dtype=complex)
        for pair in range(3):
            source = value["templates"][target]["pairs"][pair]
            cross[pair, bins] = 100 * (np.asarray(source["phase_real"]) +
                                       1j * np.asarray(source["phase_imag"]))
        scores, details = parsed.score(power, cross, noise, nfft=2048, sample_rate=16000)
        self.assertEqual(int(np.argmax(scores)), target)
        self.assertGreater(scores[target], np.partition(scores, -2)[-2] + 0.1)
        self.assertGreater(details[target]["support"], 100)

    def test_continuous_search_interpolates_complex_phase_across_anchor_wrap(self):
        parsed = FingerprintModel(model())
        target_angle = 22.0
        target = int(np.flatnonzero(parsed.search_angles == target_angle)[0])
        bins = np.rint(parsed.frequencies * 2048 / 16000).astype(int)
        power = np.full((1025, 3), 100.0)
        noise = np.ones((1025, 3))
        cross = np.zeros((3, 1025), dtype=complex)
        for pair in range(3):
            cross[pair, bins] = 100 * parsed._dense_unit[target, pair]
        scores, _details = parsed.score(power, cross, noise, nfft=2048,
                                         sample_rate=16000, continuous=True)
        estimate = parsed.search_angles[int(np.argmax(scores))]
        self.assertLessEqual(abs((estimate-target_angle+180) % 360-180), 2)
        self.assertEqual(parsed.sector_for(estimate), 0)
        self.assertEqual(parsed.output_resolution_deg, 1)
        self.assertEqual(parsed.resolution_deg, 45)

    def test_runtime_search_resolution_can_be_coarsened(self):
        parsed = FingerprintModel(model(), runtime_resolution_deg=5)
        self.assertEqual(parsed.output_resolution_deg, 5)
        self.assertEqual(len(parsed.search_angles), 72)
        self.assertEqual(parsed.search_angles[0], -180)
        self.assertEqual(parsed.search_angles[-1], 175)

    def test_hash_relevant_content_and_frequency_grid_are_strict(self):
        value = model()
        broken = copy.deepcopy(value)
        broken["frequency_hz"][0] += 1
        parsed = FingerprintModel(broken)
        with self.assertRaisesRegex(ValueError, "align"):
            parsed.score(np.ones((1025, 3)), np.ones((3, 1025)), np.ones((1025, 3)),
                         nfft=2048, sample_rate=16000)


if __name__ == "__main__":
    unittest.main()
