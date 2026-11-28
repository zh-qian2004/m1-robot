"""Synthetic tests for the user-driven horizontal geometry fit."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.geometry_calibration import fit_geometry_model, PAIRS


class GeometryCalibrationTest(unittest.TestCase):
    def templates(self):
        sample_rate, sound_speed = 16000, 343.0
        positions = np.array([[0, 0, 0], [0.055, 0.045, 0], [0.06, -0.04, 0]])
        channel_delays = np.array([0, 0.65, -0.35])
        result = []
        for angle in range(-180, 180, 30):
            radians = np.radians(angle)
            direction = np.array([np.cos(radians), np.sin(radians), 0])
            arrivals = -positions @ direction * sample_rate/sound_speed + channel_delays
            delays = [float(arrivals[i]-arrivals[j]) for i, j in PAIRS]
            result.append({"label": f"geometry_{angle}", "azimuth_deg": angle,
                           "delays_samples": delays, "tdoa_mad_samples": [0.12, 0.14, 0.13],
                           "accepted_frames": 25})
        return result, positions, channel_delays

    def test_fit_recovers_effective_geometry_delays_and_closure(self):
        templates, positions, channel_delays = self.templates()
        model = fit_geometry_model(templates)
        self.assertEqual(model["schema"], "m1-localization-calibration/v2")
        self.assertEqual(model["mode"], "geometry_2d")
        self.assertEqual(model["channel_mapping"], ["rear", "left_shoulder", "right_shoulder"])
        np.testing.assert_allclose(model["microphones_m"], positions, atol=1e-6)
        np.testing.assert_allclose(model["channel_delay_samples"], channel_delays, atol=1e-6)
        self.assertEqual(model["fit"]["directions_used"], 12)
        self.assertLess(model["fit"]["residual_p90_samples"], 1e-5)
        self.assertAlmostEqual(sum(model["pair_weights"]), 3, places=5)

    def test_fit_rejects_sparse_or_one_sided_directions(self):
        templates, _, _ = self.templates()
        with self.assertRaisesRegex(ValueError, "eight"):
            fit_geometry_model(templates[:7])
        one_sided = [dict(item, azimuth_deg=index*10) for index, item in enumerate(templates[:8])]
        with self.assertRaisesRegex(ValueError, "full circle"):
            fit_geometry_model(one_sided)


if __name__ == "__main__":
    unittest.main()
