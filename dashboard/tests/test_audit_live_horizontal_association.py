import copy
import importlib.util
from pathlib import Path
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dashboard/scripts/audit-live-horizontal-association.py"
SPEC = importlib.util.spec_from_file_location("audit_live_horizontal_association", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
PROFILE = {
    "schema": "m1-horizontal-bearing-profile/v1", "profile_id": "test",
    "component_verified": True,
    "model": {"verified": True, "source_width": 960, "source_height": 544,
              "tan_slope_per_pixel": 1 / 480, "tan_intercept": -1,
              "robot_bearing_sign": 1},
    "head_reference": {"yaw_deg_median": 0, "pitch_deg_median": -28},
    "lidar_mount_observation": {"observed_consistent": True, "yaw_deg": 0,
                                "translation": [0, 0, 0]},
}


def snapshot(sequence, person=False):
    tracks = []
    if person:
        tracks = [{"label": "person", "track_state": "confirmed", "missed_frames": 0,
                   "track_id": 7, "bbox": {"x1": 432, "x2": 528, "y1": 20, "y2": 500}}]
    ranges = [5.0] * 121
    for index in range(57, 64):
        ranges[index] = 2.0
    return {"server_mono": 10 + sequence,
        "vision": {"age_seconds": 0.05, "result": {"source_width": 960, "source_height": 544,
            "source_frame_sequence": sequence, "tracks": tracks}},
        "sensors": {"head": {"yaw_deg": 0, "pitch_deg": -28},
            "scan": {"sequence": sequence, "age_ms": 100, "valid_count": 121,
                "angle_min": -0.6, "angle_increment": 0.01, "range_min": 0.05,
                "range_max": 10, "ranges": ranges}}}


class AuditLiveHorizontalAssociationTest(unittest.TestCase):
    def run_audit(self, values):
        iterator = iter(copy.deepcopy(values))
        with mock.patch.object(MODULE, "_get", side_effect=lambda *_: next(iterator)), \
                mock.patch.object(MODULE.time, "sleep", return_value=None):
            return MODULE.audit("http://robot", copy.deepcopy(PROFILE), count=len(values), interval_seconds=0)

    def test_no_person_keeps_range_unverified(self):
        result = self.run_audit([snapshot(1), snapshot(2)])
        self.assertTrue(result["checks"]["fresh_advancing_lidar"])
        self.assertFalse(result["checks"]["visible_person_observed"])
        self.assertFalse(result["checks"]["range_association_verified"])
        self.assertEqual(result["decision"], "no_visible_person_for_live_association")

    def test_person_produces_diagnostic_cluster_without_promoting_verification(self):
        result = self.run_audit([snapshot(1, True), snapshot(2, True)])
        self.assertTrue(result["checks"]["candidate_lidar_cluster_observed"])
        self.assertFalse(result["checks"]["range_association_verified"])
        self.assertIn("requires_known-position_validation", result["decision"])


if __name__ == "__main__":
    unittest.main()
