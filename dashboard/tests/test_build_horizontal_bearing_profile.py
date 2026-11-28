import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dashboard/scripts/build-horizontal-bearing-profile.py"
SPEC = importlib.util.spec_from_file_location("build_horizontal_bearing_profile", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
SESSION = ROOT / "dashboard/data/approach-calibration-sessions/20261115T070258.931259Z"


class BuildHorizontalBearingProfileTest(unittest.TestCase):
    def test_existing_static_evidence_passes_saved_holdout_without_becoming_deployable(self):
        profile = MODULE.build(SESSION)
        self.assertTrue(profile["component_verified"])
        self.assertFalse(profile["deployable_as_complete_approach_profile"])
        self.assertEqual(profile["model"]["source_width"], 960)
        self.assertEqual(profile["model"]["source_height"], 544)
        self.assertLess(profile["verification"]["maximum_holdout_error_deg"], 1.5)
        self.assertTrue(profile["lidar_mount_observation"]["observed_consistent"])
        self.assertFalse(profile["lidar_mount_observation"]["range_association_verified"])
        self.assertEqual([item["phase"] for item in profile["verification"]["holdout"]],
                         ["left_holdout", "right_holdout"])
        self.assertEqual(profile["source_evidence"]["excluded_conflicting_phase"], "front_holdout")

    def test_output_is_reproducible_and_explicitly_motion_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            first = MODULE.write_outputs(SESSION, Path(directory) / "first")
            second = MODULE.write_outputs(SESSION, Path(directory) / "second")
            self.assertEqual(first, second)
            report = (Path(directory) / "first/report.md").read_text(encoding="utf-8")
            self.assertIn("Complete approach profile deployable: `false`", report)

    def test_unreasonably_tight_holdout_gate_fails_closed(self):
        with self.assertRaises(MODULE.BuildError):
            MODULE.build(SESSION, max_holdout_error_deg=0.01)

    def test_robot_left_sign_requires_valid_explicit_annotation(self):
        annotation = ROOT / "artifacts/lidar-person-analysis-20261128T114816Z/operator-annotation.json"
        profile = MODULE.build(SESSION, robot_bearing_sign=-1, sign_evidence_path=annotation)
        self.assertEqual(profile["model"]["robot_bearing_sign"], -1)
        self.assertEqual(profile["model"]["robot_bearing_convention"], "positive_left")
        self.assertIsNotNone(profile["model"]["sign_evidence"])


if __name__ == "__main__":
    unittest.main()
