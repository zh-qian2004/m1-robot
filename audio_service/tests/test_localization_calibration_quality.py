"""Acceptance checks measure joint consistency and reused audio explicitly."""
import copy
import json
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.calibration_quality import evaluate_calibration, assess_model_quality


def support(count, stride=1):
    return [{"sequence": 100 + index * stride, "window_chunks": 5,
             "start_ms": index * stride * 64.0, "end_ms": index * stride * 64.0 + 320}
            for index in range(count)]


class CalibrationQualityTest(unittest.TestCase):
    def test_supported_cloud_trims_a_separate_joint_peak_before_template_statistics(self):
        rng = np.random.default_rng(42)
        core = rng.normal(0, .025, (40, 3)) + [1.2, 2.1, .9]
        alternate = rng.normal(0, .02, (5, 3)) + [8, 9, 1]
        values = np.concatenate([core, alternate])
        report = evaluate_calibration(values, support(len(values)))
        self.assertTrue(report["accepted"], report)
        self.assertEqual(report["inlier_samples"], 40)
        self.assertEqual(report["outlier_samples"], 5)
        self.assertEqual(report["support"]["nonoverlap_windows"], 8)
        np.testing.assert_allclose(report["median_delays_samples"], np.median(core, axis=0))
        np.testing.assert_allclose(report["tdoa_mad_samples"], np.median(abs(core-np.median(core, axis=0)), axis=0))

    def test_equal_clusters_are_ambiguous_rather_than_a_fabricated_coordinate_median(self):
        values = np.array([[0, 2, 2]]*20 + [[7, 9, 2]]*20, dtype=float)
        report = evaluate_calibration(values, support(40))
        self.assertFalse(report["accepted"])
        self.assertIn("ambiguous_clusters", report["reasons"])
        self.assertEqual(report["inlier_samples"], 20)
        self.assertEqual(report["competing_cluster_samples"], 20)
        self.assertIn(report["median_delays_samples"], [[0, 2, 2], [7, 9, 2]])

    def test_a_chain_of_intermediate_points_does_not_join_distinct_peak_branches(self):
        values = np.column_stack([np.arange(0, 8, .2), np.arange(0, 8, .2), np.zeros(40)])
        report = evaluate_calibration(values, support(40))
        self.assertFalse(report["accepted"])
        self.assertLess(report["inlier_fraction"], .3)

    def test_overlapping_windows_and_repeated_sequence_do_not_count_as_independent(self):
        values = np.tile([1, 2, 1], (20, 1))
        report = evaluate_calibration(values, support(20))
        self.assertEqual(report["support"]["nonoverlap_windows"], 4)
        self.assertIn("insufficient_nonoverlap_windows", report["reasons"])
        repeated = [support(1)[0]] * 20
        report = evaluate_calibration(values, repeated)
        self.assertEqual(report["support"]["nonoverlap_windows"], 1)
        self.assertFalse(report["accepted"])

    def test_missing_timestamps_do_not_create_supported_quality(self):
        report = evaluate_calibration(np.tile([1, 2, 1], (40, 1)))
        self.assertIn("missing_time_support", report["reasons"])
        self.assertFalse(report["accepted"])

    def test_real_user_capture_has_eleven_core_vectors_but_insufficient_support(self):
        path = Path(__file__).parent / "fixtures" / "calibration-right-20261114.json"
        case = json.loads(path.read_text(encoding="utf-8"))
        report = evaluate_calibration(case["vectors"], case["supports"])
        self.assertEqual((report["total_samples"], report["inlier_samples"], report["outlier_samples"]), (14, 11, 3))
        self.assertEqual(report["support"]["nonoverlap_windows"], 4)
        self.assertAlmostEqual(report["support"]["covered_seconds"], 1.472656)
        self.assertIn("too_many_outliers", report["reasons"])
        self.assertIn("insufficient_nonoverlap_windows", report["reasons"])
        self.assertFalse(report["accepted"])

    def test_legacy_model_stays_unchanged_and_is_explicitly_limited(self):
        model = {"templates": [{"label": label, "accepted_frames": frames,
                                "delays_samples": [1, 2, 1]} for label, frames in [("front", 55), ("left", 29), ("right", 14)]]}
        original = copy.deepcopy(model)
        quality = assess_model_quality(model)
        self.assertEqual(quality["quality"], "limited")
        self.assertFalse(quality["accuracy_verified"])
        self.assertTrue(all(item["quality"] == "limited" for item in quality["templates"]))
        self.assertEqual(model, original)


if __name__ == "__main__":
    unittest.main()
