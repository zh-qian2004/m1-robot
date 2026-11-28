import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dashboard/scripts/analyze-lidar-person-session.py"
SPEC = importlib.util.spec_from_file_location("analyze_lidar_person_session", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
SESSION = ROOT / "dashboard/data/approach-calibration-sessions/20261128T114816.662247Z"
PROFILE = ROOT / "artifacts/horizontal-bearing-profile-20261128/horizontal-bearing-profile.json"
CORRECTED_PROFILE = ROOT / "artifacts/horizontal-bearing-profile-robot-left-20261128/horizontal-bearing-profile.json"


class AnalyzeLidarPersonSessionTest(unittest.TestCase):
    def test_uncorrected_sign_cross_sensor_match_passes_but_external_label_fails(self):
        result = MODULE.analyze(SESSION, PROFILE)
        self.assertTrue(result["cross_sensor_association_passed"])
        self.assertFalse(result["operator_ground_truth_consistency_passed"])
        self.assertFalse(result["deployable"])
        self.assertIn("operator_ground_truth_bearing_or_distance_conflict", result["blocking_reasons"])
        self.assertGreaterEqual(result["phases"][0]["unambiguous_rate"], 0.75)
        self.assertGreaterEqual(result["phases"][1]["unambiguous_rate"], 0.75)

    def test_report_keeps_both_gates_visible(self):
        report = MODULE._report(MODULE.analyze(SESSION, PROFILE))
        self.assertIn("Cross-sensor association passed: `true`", report)
        self.assertIn("Operator ground-truth consistency passed: `false`", report)
        self.assertIn("Complete approach profile deployable: `false`", report)

    def test_operator_confirmed_robot_left_sign_verifies_range_component_only(self):
        result = MODULE.analyze(SESSION, CORRECTED_PROFILE)
        self.assertTrue(result["cross_sensor_association_passed"])
        self.assertTrue(result["operator_ground_truth_consistency_passed"])
        self.assertTrue(result["range_component_verified"])
        self.assertFalse(result["deployable_as_complete_approach_profile"])
        self.assertFalse(result["deployable"])
        self.assertEqual(result["blocking_reasons"], [])


if __name__ == "__main__":
    unittest.main()
