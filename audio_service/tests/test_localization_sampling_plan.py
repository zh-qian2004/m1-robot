"""Pure geometry and provenance checks; never access audio hardware or a robot."""
import copy
import importlib.util
import json
import math
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "localization_sampling_plan", ROOT / "scripts" / "localization_sampling_plan.py"
)
PLAN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PLAN)
EXAMPLE = ROOT / "config" / "sampling-plans" / "grid-1m.json"


class SamplingPlanTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        # Unit cases model an unmeasured setup, independent of later field updates.
        self.raw.update(mic_height_m=.35, source_height_m=None, room_label=None)

    def test_square_plan_preserves_estimated_height_and_pending_measurements(self):
        plan = PLAN.normalize_plan(self.raw)
        self.assertEqual(plan["mic_height_m"], .35)
        self.assertIs(plan["mic_height_estimated"], True)
        self.assertIsNone(plan["source_height_m"])
        self.assertIsNone(plan["room_label"])
        self.assertEqual(len(PLAN.trials_from_plan(plan)), 16)
        self.assertEqual({round(point["distance_m"], 3) for point in plan["points"]}, {.335, .447})
        self.assertTrue(all(abs(point["x_m"]) <= .5 and abs(point["y_m"]) <= .5
                            for point in plan["points"]))
        self.assertTrue(all(abs(point["expected_azimuth_deg"]) % 30 != 0 for point in plan["points"]))
        self.assertIsNone(plan["points"][0]["slant_distance_m"])

    def test_normalization_is_idempotent_and_does_not_modify_input(self):
        before = copy.deepcopy(self.raw)
        plan = PLAN.normalize_plan(self.raw)
        self.assertEqual(self.raw, before)
        self.assertEqual(PLAN.normalize_plan(plan), plan)
        frozen = json.loads(json.dumps(plan, allow_nan=False))
        self.assertEqual(PLAN.trials_from_plan(frozen), PLAN.trials_from_plan(PLAN.normalize_plan(frozen)))

    def test_horizontal_distance_and_height_are_kept_separate(self):
        self.raw["source_height_m"] = .65
        plan = PLAN.normalize_plan(self.raw)
        point = plan["points"][0]
        distance = math.hypot(.3, .15)
        self.assertAlmostEqual(point["distance_m"], distance)
        self.assertAlmostEqual(point["expected_azimuth_deg"], math.degrees(math.atan2(.15, .3)))
        self.assertAlmostEqual(point["height_difference_m"], .3)
        self.assertAlmostEqual(point["slant_distance_m"], math.hypot(distance, .3))
        self.assertAlmostEqual(point["expected_elevation_deg"], math.degrees(math.atan2(.3, distance)))

    def test_arbitrary_points_are_not_expanded_to_a_cartesian_product(self):
        self.raw["points"] = self.raw["points"][:3]
        plan = PLAN.normalize_plan(self.raw)
        trials = PLAN.trials_from_plan(plan)
        self.assertEqual(len(trials), 6)
        first = PLAN.point_for_trial(plan, *trials[0][:2])
        self.assertEqual(first["id"], self.raw["points"][0]["id"])
        first["id"] = "changed"
        self.assertNotEqual(first, plan["points"][0])
        with self.assertRaisesRegex(ValueError, "唯一"):
            PLAN.point_for_trial(plan, 5, 0)

    def test_rear_axis_uses_one_canonical_angle(self):
        self.raw["points"] = [{"id": "rear", "x_m": -.4, "y_m": 0}]
        self.assertEqual(PLAN.normalize_plan(self.raw)["points"][0]["expected_azimuth_deg"], -180)

    def test_preview_explains_pending_facts_scope_and_builtin_speakers(self):
        preview = PLAN.format_plan(PLAN.normalize_plan(self.raw))
        for expected in ("待提供", "估计值", "待实测提供", "内置扬声器", "有效发声单元",
                         "机器人左侧", "16 段正样本", "远场", "360°"):
            self.assertIn(expected, preview)

    def test_bad_schema_and_structure_are_rejected(self):
        for bad in ([], None, {}, {"schema": "unknown"}):
            with self.subTest(value=bad), self.assertRaisesRegex(ValueError, "schema"):
                PLAN.normalize_plan(bad)
        for points in ([], [None], self.raw["points"] * 13):
            bad = copy.deepcopy(self.raw)
            bad["points"] = points
            with self.subTest(points=len(points)), self.assertRaises(ValueError):
                PLAN.normalize_plan(bad)

    def test_duplicate_ids_coordinates_and_unsafe_identifiers_are_rejected(self):
        mutations = [
            {"id": self.raw["points"][0]["id"]},
            {"x_m": .3, "y_m": .15},
            {"id": "../unsafe"},
            {"id": "中文"},
        ]
        for mutation in mutations:
            bad = copy.deepcopy(self.raw)
            bad["points"][1].update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                PLAN.normalize_plan(bad)

    def test_nonfinite_coordinates_distances_and_boundaries_are_rejected(self):
        for x, y in ((float("nan"), .2), (float("inf"), 0), (True, .2), (".4", .2),
                     (.51, 0), (0, -.51), (.1, .1), (0, 0)):
            bad = copy.deepcopy(self.raw)
            bad["points"] = [{"id": "bad", "x_m": x, "y_m": y}]
            with self.subTest(x=x, y=y), self.assertRaises(ValueError):
                PLAN.normalize_plan(bad)
        bad = copy.deepcopy(self.raw)
        bad["area"].update(width_m=20, depth_m=20)
        bad["points"] = [{"id": "too_far", "x_m": 7, "y_m": 0}]
        with self.assertRaisesRegex(ValueError, "水平距离"):
            PLAN.normalize_plan(bad)

    def test_bad_dimensions_height_and_plan_metadata_are_rejected(self):
        updates = [
            {"area": {"width_m": 0, "depth_m": 1}},
            {"area": {"width_m": 1, "depth_m": float("inf")}},
            {"area": {"width_m": 1, "depth_m": 1, "origin": "corner"}},
            {"coordinate_frame": "world"}, {"axes": {"x": "right", "y": "front"}},
            {"mic_height_m": -.1}, {"source_height_m": float("nan")},
            {"mic_height_estimated": "true"}, {"room_label": " "},
            {"repeats": True}, {"repeats": 2.0}, {"duration_seconds": 20},
            {"playback": {"channel": "stereo"}},
            {"playback": {"require_effective_single_source": "false"}},
        ]
        for update in updates:
            bad = {**self.raw, **update}
            with self.subTest(update=update), self.assertRaises(ValueError):
                PLAN.normalize_plan(bad)

    def test_load_rejects_oversized_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.json"
            path.write_text(" " * (PLAN.MAX_PLAN_BYTES + 1), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "1 MiB"):
                PLAN.load_plan(path)


if __name__ == "__main__":
    unittest.main()
