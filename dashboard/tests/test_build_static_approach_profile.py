import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dashboard/scripts/build-static-approach-profile.py"
SPEC = importlib.util.spec_from_file_location("build_static_approach_profile", SCRIPT)
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


class StaticApproachProfileBuilderTest(unittest.TestCase):
    def evidence(self):
        horizontal = {
            "schema": "m1-horizontal-bearing-profile/v1", "component_verified": True,
            "profile_id": "bearing-a",
            "model": {"verified": True, "evidence_id": "bearing-evidence",
                      "robot_bearing_convention": "positive_left", "robot_bearing_sign": -1,
                      "source_width": 960, "source_height": 544,
                      "tan_slope_per_pixel": .003, "tan_intercept": -1.5},
            "lidar_mount_observation": {"observed_consistent": True, "source_frame": "laser_frame",
                "target_frame": "base_link", "translation": [0., 0., .35], "rotation": [0., 0., 0., 1.]},
            "head_reference": {"verified_for_component": True, "yaw_deg_median": .3,
                               "pitch_deg_median": -28.2},
        }
        analysis = {"schema": "m1-lidar-person-session-analysis/v1", "profile_id": "bearing-a",
            "session_id": "session-a", "range_component_verified": True,
            "cross_sensor_association_passed": True, "operator_ground_truth_consistency_passed": True,
            "fixed_gates": {"minimum_cluster_points": 3, "cluster_range_gap_m": .2}}
        return horizontal, analysis

    def test_builds_verified_static_geometry_but_keeps_motion_gates_closed(self):
        horizontal, analysis = self.evidence()
        result = BUILDER.build(horizontal, analysis)
        self.assertEqual(result["schema"], BUILDER.SCHEMA)
        self.assertFalse(result["deployable"])
        self.assertFalse(result["motion_allowed"])
        self.assertTrue(result["camera"]["horizontal_bearing_model"]["verified"])
        self.assertTrue(result["fusion_config"]["range_association_profile"]["verified"])
        self.assertEqual(result["fusion_config"]["range_association_profile"]["lidar_bearing_sign"], -1)
        self.assertEqual(result["transforms"]["mic_frame"], "base_link")
        self.assertEqual(result["transforms"]["T_base_from_mic"][0][0], 1.)
        self.assertFalse(result["timing"]["utterance"]["verified"])
        self.assertFalse(result["native_target_mapping"]["verified"])
        route = result["geometric_motion_route"]
        self.assertFalse(route["vehicle_footprint"]["verified"])
        self.assertEqual(route["vehicle_footprint"]["configured_candidates"][0]["width_m"], .24)
        self.assertEqual(route["vehicle_footprint"]["configured_candidates"][1]["radius_m"], .21)
        self.assertFalse(route["obstacle_clearance"]["verified"])
        self.assertEqual(route["obstacle_clearance"]["configured_candidate_m"], .25)

    def test_rejects_unverified_or_mismatched_evidence(self):
        horizontal, analysis = self.evidence()
        analysis["range_component_verified"] = False
        with self.assertRaises(BUILDER.BuildError):
            BUILDER.build(horizontal, analysis)
        analysis["range_component_verified"] = True
        analysis["profile_id"] = "different"
        with self.assertRaises(BUILDER.BuildError):
            BUILDER.build(horizontal, analysis)

    def test_cli_output_is_deterministic(self):
        horizontal, analysis = self.evidence()
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            hp, ra, first, second = [directory / name for name in ("h.json", "a.json", "one.json", "two.json")]
            hp.write_text(json.dumps(horizontal), encoding="utf-8")
            ra.write_text(json.dumps(analysis), encoding="utf-8")
            argv = ["--horizontal-profile", str(hp), "--range-analysis", str(ra)]
            self.assertEqual(BUILDER.main(argv + ["--output", str(first)]), 0)
            self.assertEqual(BUILDER.main(argv + ["--output", str(second)]), 0)
            self.assertEqual(first.read_bytes(), second.read_bytes())


if __name__ == "__main__":
    unittest.main()
