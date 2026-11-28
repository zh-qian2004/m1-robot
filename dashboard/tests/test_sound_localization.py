import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ros_collector import parse_keyword_localization, parse_polar_localization  # noqa: E402
from state import StateStore  # noqa: E402


CONFIG = json.loads((ROOT / "config" / "dashboard.json").read_text(encoding="utf-8"))


class SoundLocalizationParserTest(unittest.TestCase):
    def test_keyword_event_and_angle_are_preserved(self):
        result = parse_keyword_localization([7, 330, 99])
        self.assertTrue(result["valid"])
        self.assertEqual(result["event_code"], 7)
        self.assertEqual(result["azimuth_deg"], -30.0)
        self.assertEqual(result["raw"], [7, 330, 99])
        self.assertEqual(result["angle_convention"], "vendor_unverified")

    def test_keyword_without_angle_is_not_valid(self):
        result = parse_keyword_localization([1])
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "missing_angle")

    def test_polar_json_exposes_angle_and_vendor_metadata(self):
        result = parse_polar_localization(json.dumps({
            "distance": 1.2345,
            "angle": -25,
            "has_face": True,
            "face_confidence": 0.88,
            "head_pose_valid": True,
        }))
        self.assertTrue(result["valid"])
        self.assertEqual(result["azimuth_deg"], -25.0)
        self.assertEqual(result["distance_m"], 1.234)
        self.assertIsNone(result["confidence"])
        self.assertEqual(result["face_confidence"], 0.88)

    def test_invalid_polar_json_is_reported(self):
        result = parse_polar_localization("not-json")
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "invalid_json")

    def test_lost_visual_target_is_not_a_sound_at_zero_degrees(self):
        result = parse_polar_localization('{"angle":0,"distance":-1,"head_buffer":-1}')
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "target_lost")
        self.assertEqual(result["kind"], "visual_person")


class SoundLocalizationStateTest(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.store = StateStore(self.config)

    def test_visual_polar_target_never_overrides_real_sound_direction(self):
        self.store.update_audio_source_localization(
            parse_keyword_localization([1, 15]), received_wall=1000.0, received_mono=10.0)
        self.store.update_audio_source_localization(
            parse_polar_localization('{"angle": 25, "distance": 1.5}'),
            received_wall=1001.0,
            received_mono=10.5,
        )
        with patch("state.time.monotonic", return_value=11.0):
            value = self.store.snapshot()["sensors"]["audio"]["summary"]["source_localization"]
        self.assertTrue(value["valid"])
        self.assertEqual(value["source"], "vendor_kw_detect")
        self.assertEqual(value["azimuth_deg"], 15.0)
        self.assertEqual(value["age_ms"], 1000.0)

    def test_visual_target_only_is_not_reported_as_sound(self):
        self.store.update_audio_source_localization(
            parse_polar_localization('{"angle":25,"distance":1.5}'))
        self.assertEqual(self.store.audio_source_localization()["reason"], "no_data")
        self.store.update_audio_visual_target(
            parse_polar_localization('{"angle":25,"distance":1.5}'))
        self.assertTrue(self.store.audio_visual_target()["valid"])
        self.assertEqual(self.store.audio_visual_target()["source"], "vendor_visual_person")

    def test_expired_result_keeps_last_value_but_is_invalid(self):
        self.store.update_audio_source_localization(
            parse_keyword_localization([1, 45]), received_wall=1000.0, received_mono=10.0)
        with patch("state.time.monotonic", return_value=13.0):
            value = self.store.snapshot()["sensors"]["audio"]["summary"]["source_localization"]
        self.assertFalse(value["valid"])
        self.assertEqual(value["azimuth_deg"], 45.0)
        self.assertEqual(value["reason"], "stale")


if __name__ == "__main__":
    unittest.main()
