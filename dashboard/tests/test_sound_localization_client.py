import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sound_localization_client import SoundLocalizationClient


class SoundLocalizationClientTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.payload = {"valid": True, "azimuth_deg": 45, "elevation_deg": None,
                        "age_ms": 50, "calibration": {"calibrated": True}}
        self.calls = []

        def transport(method, path, payload, timeout):
            self.calls.append((method, path, payload))
            return 200, self.payload

        self.client = SoundLocalizationClient(transport=transport, clock=lambda: self.now)

    def test_cached_valid_result_expires_without_relabeling_old_data_as_fresh(self):
        self.client.refresh()
        self.assertTrue(self.client.snapshot()["valid"])
        self.now += 0.6
        value = self.client.snapshot()
        self.assertFalse(value["valid"])
        self.assertEqual(value["reason"], "stale")
        self.assertIsNone(value["azimuth_deg"])
        self.assertEqual(value["age_ms"], 650)

    def test_uncalibrated_or_missing_angle_cannot_be_reported_as_zero(self):
        self.payload["calibration"]["calibrated"] = False
        value = self.client.refresh()
        self.assertFalse(value["valid"])
        self.assertEqual(value["reason"], "uncalibrated")
        self.payload["calibration"]["calibrated"] = True
        self.payload["azimuth_deg"] = None
        self.assertIsNone(self.client.refresh()["azimuth_deg"])

    def test_transport_failure_clears_prior_valid_sound_and_never_uses_vision(self):
        self.client.refresh()
        self.client.transport = lambda *args: (_ for _ in ()).throw(TimeoutError("timed out"))
        value = self.client.refresh()
        self.assertFalse(value["valid"])
        self.assertFalse(value["online"])
        self.assertEqual(value["reason"], "localization_unavailable")
        self.assertIsNone(value["azimuth_deg"])
        self.assertEqual(value["frame"], "mic_array")

    def test_http_success_preserves_worker_capture_offline_state(self):
        self.client.refresh()
        self.payload.update(online=False, valid=False, reason="capture_unavailable",
                            capture={"online": False})
        value = self.client.refresh()
        self.assertFalse(value["online"])
        self.assertFalse(value["capture"]["online"])
        self.assertFalse(value["valid"])
        self.assertEqual(value["reason"], "capture_unavailable")
        self.assertIsNone(value["azimuth_deg"])
        self.assertFalse(self.client.snapshot()["online"])
        self.assertFalse(self.payload["online"])

    def test_http_success_defaults_online_only_when_worker_omits_it(self):
        self.assertNotIn("online", self.payload)
        value = self.client.refresh()
        self.assertTrue(value["online"])
        self.assertTrue(value["valid"])
        self.assertNotIn("online", self.payload)

    def test_recent_observation_ages_without_becoming_a_current_result(self):
        self.payload.update(online=True, valid=False, reason="silent", capture={"online": True},
            recent_observation={"available": True, "label": "left", "azimuth_deg": 45,
                                "age_ms": 500, "max_age_ms": 3000})
        self.client.refresh()
        self.now += 0.3
        value = self.client.snapshot()
        self.assertFalse(value["valid"])
        self.assertIsNone(value["azimuth_deg"])
        self.assertTrue(value["recent_observation"]["available"])
        self.assertEqual(value["recent_observation"]["age_ms"], 800)
        self.assertFalse(value["recent_observation"]["is_current"])
        self.assertEqual(self.payload["recent_observation"]["age_ms"], 500)
        self.assertEqual(self.client.gaze_snapshot()["recent_observation"]["age_ms"], 800)

    def test_recent_observation_expires_and_is_cleared_when_worker_goes_offline(self):
        self.payload.update(online=True, valid=False, capture={"online": True},
            recent_observation={"available": True, "label": "right", "azimuth_deg": -45,
                                "age_ms": 2990, "max_age_ms": 3000})
        self.client.refresh()
        self.now += 0.02
        expired = self.client.snapshot()["recent_observation"]
        self.assertFalse(expired["available"])
        self.assertEqual(expired["reason"], "stale")
        self.assertIsNone(expired["azimuth_deg"])
        self.payload["recent_observation"]["age_ms"] = 10
        self.payload["online"] = False
        offline = self.client.refresh()["recent_observation"]
        self.assertFalse(offline["available"])
        self.assertEqual(offline["reason"], "localization_unavailable")
        self.assertIsNone(offline["label"])

    def test_recent_observation_cannot_survive_a_stalled_proxy_cache(self):
        self.payload.update(online=True, valid=False, capture={"online": True},
            recent_observation={"available": True, "label": "front", "azimuth_deg": 0,
                                "age_ms": 10, "max_age_ms": 3000})
        self.client.refresh()
        self.now += 1.6
        value = self.client.snapshot()
        self.assertFalse(value["online"])
        self.assertFalse(value["recent_observation"]["available"])

    def test_calibration_preserves_http_error_and_forwards_exact_labels(self):
        payload = {"label": "left", "azimuth_deg": 45, "duration_seconds": 4}
        status, _ = self.client.control_calibration("start", payload)
        self.assertEqual(status, 200)
        self.assertEqual(self.calls[0], ("POST", "/api/audio/localization/calibration/start", payload))
        self.client.transport = lambda *args: (409, {"error": {"code": "already_collecting"}})
        status, body = self.client.control_calibration("commit")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "already_collecting")
        with self.assertRaises(ValueError):
            self.client.control_calibration("delete_everything")

    def test_geometry_commit_forwards_model_without_mutation(self):
        model = {"schema": "m1-localization-calibration/v2", "mode": "geometry_2d"}
        status, _ = self.client.commit_geometry(model)
        self.assertEqual(status, 200)
        self.assertEqual(self.calls[0], ("POST", "/api/audio/localization/geometry/commit", model))


if __name__ == "__main__":
    unittest.main()
