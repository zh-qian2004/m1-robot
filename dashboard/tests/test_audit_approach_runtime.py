"""Read-only input reports must not conflate receipt, capture or calibration."""
import importlib.util
import json
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location("runtime_audit", Path(__file__).resolve().parents[1]
                                             / "scripts" / "audit-approach-runtime.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class InputStateTest(unittest.TestCase):
    def report(self, sensors=None, sound=None, vision=None, profile=None, config=None):
        return audit.input_state(sensors or {}, sound or {}, vision or {}, profile or {}, config or {})

    def test_separate_capture_and_receipt_ages_use_only_robot_anchor(self):
        result = self.report(sensors={"server_mono": 100, "sensors": {
            "scan": {"frame_id": "laser", "received_mono": 99.95, "captured_mono": 99.7,
                     "timestamp_valid": True, "timestamp_source": "message_header_ros_clock"},
            "head": {"received_mono": 99.98, "timestamp_valid": False},
            "vehicle": {"received_mono": 99.99, "units_verified": False}}},
            sound={"analysis_window": {"end_mono": 99.6, "timestamp_kind": "alsa_estimate"}},
            vision={"result": {"source_capture_mono": 99.65, "received_monotonic": 99.9}})
        rows = result["inputs"]
        self.assertEqual(rows["scan"]["timing"]["capture_age_ms"], 300)
        self.assertEqual(rows["scan"]["timing"]["receipt_age_ms"], 50)
        self.assertTrue(rows["scan"]["timing"]["timestamp_valid"])
        self.assertIsNone(rows["head"]["timing"]["capture_age_ms"])
        self.assertFalse(rows["head"]["timing"]["timestamp_valid"])
        self.assertEqual(rows["sound"]["timing"]["capture_age_ms"], 400)
        self.assertIsNone(rows["sound"]["timing"]["timestamp_valid"])
        self.assertIsNone(rows["sound"]["timing"]["receipt_age_ms"])
        self.assertEqual(rows["vision"]["timing"]["capture_age_ms"], 350)
        self.assertEqual(rows["vision"]["timing"]["receipt_age_ms"], 100)
        self.assertIsNone(rows["vehicle"]["frame"])
        self.assertFalse(rows["vehicle"]["units_verified"])

    def test_missing_or_future_clock_never_looks_fresh(self):
        for anchor in (None, float("nan"), False, 99):
            with self.subTest(anchor=anchor):
                result = self.report(sensors={"server_mono": anchor, "sensors": {
                    "scan": {"captured_mono": 100, "received_mono": 100}}})
                timing = result["inputs"]["scan"]["timing"]
                self.assertIsNone(timing["capture_age_ms"])
                self.assertIsNone(timing["receipt_age_ms"])
                json.dumps(result, allow_nan=False)
        self.assertEqual(timing["clock_error"], "timestamp_after_audit_anchor")

    def test_camera_header_is_never_substituted_for_detector_frame(self):
        result = self.report(sensors={"server_mono": 100, "sensors": {
            "camera_source_header": {"received_mono": 99.99, "captured_mono": 99.98,
                                     "frame_id": "camera", "timestamp_valid": True}}})
        row = result["inputs"]["vision"]
        self.assertFalse(row["present"])
        self.assertIsNone(row["confirmed_person_count"])
        self.assertIsNone(row["frame"])
        self.assertIsNone(row["timing"]["capture_age_ms"])
        self.assertIsNone(row["timing"]["receipt_age_ms"])

    def test_configured_signs_do_not_claim_field_calibration(self):
        result = self.report(profile={"profile_id": "loaded-profile", "transforms": {
            "base_frame": "base_link", "mic_frame": "mic_array", "lidar_frame": "laser",
            "head_yaw_compensation": {"yaw_sign": 1, "field_validation_required": True}},
            "camera": {"horizontal_bearing_model": {"robot_bearing_sign": -1}},
            "fusion_config": {"range_association_profile": {"lidar_bearing_sign": -1}}},
            sound={"frame": "base_link"}, config={"person_approach": {
                "development_native_target": {"angle_sign": 1, "frame": "base_link"}}})
        rows = result["inputs"]
        self.assertEqual(rows["sound"]["frame"], "base_link")
        self.assertEqual(rows["sound"]["configured_frame"], "mic_array")
        self.assertEqual(rows["vision"]["bearing_sign"], -1)
        self.assertEqual(rows["scan"]["bearing_sign"], -1)
        self.assertEqual(rows["head"]["bearing_sign"], 1)
        self.assertTrue(result["coordinate_contract"]["head_yaw_field_validation_required"])
        self.assertIn("does not validate", result["coordinate_contract"]["evidence_scope"])

    def test_projection_discards_histories_images_pcm_and_speech(self):
        extra = {"history": ["SECRET"], "pcm": "SECRET", "image": "SECRET", "transcript": "SECRET"}
        result = self.report(sensors={"server_mono": 100, "sensors": {
            "scan": {"ranges": [1]*20000, **extra}, "head": extra, "vehicle": extra}},
            sound={**extra, "recent_observation": extra}, vision={**extra, "result": {
                **extra, "tracks": [{"label": "person", "track_state": "confirmed", "missed_frames": 0, **extra},
                                     {"label": "person", "track_state": "lost"}]}})
        serialized = json.dumps(result)
        self.assertNotIn("SECRET", serialized)
        self.assertNotIn('"ranges"', serialized)
        self.assertEqual(result["inputs"]["vision"]["confirmed_person_count"], 1)
        self.assertLess(len(serialized), 8000)
        markdown = audit.input_state_markdown(result)
        for name in ("sound", "vision", "head", "scan", "vehicle"):
            self.assertIn("| " + name + " |", markdown)
        self.assertIn("unknown", markdown)


if __name__ == "__main__":
    unittest.main()
