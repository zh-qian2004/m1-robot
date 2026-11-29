import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from head_tracking import HeadTrackingController


class FakeTransport:
    def __init__(self):
        self.data = {"ready": True, "active": False, "owns_session": False,
                     "paused": False, "feedback": None, "last_error": None}
        self.calls = []

    def snapshot(self):
        return dict(self.data)

    def start_tracking(self, timeout=5):
        self.calls.append("start")
        self.data.update(active=True, owns_session=True, feedback=2)

    def stop_tracking(self, timeout=5):
        self.calls.append("stop")
        self.data.update(active=False, owns_session=False, paused=False)

    def pause(self, value):
        self.calls.append(("pause", value))
        self.data["paused"] = value

    def close(self):
        self.calls.append("close")


class HeadTrackingTest(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.observation = {"head_yaw": 12, "head_pitch": -3,
                            "ages": {"head": 0.1}, "fall_state": None,
                            "imu": {"roll": 1, "pitch": 2}}
        self.playback = False
        self.controller = HeadTrackingController(
            self.transport, lambda: self.observation,
            lambda: {"valid": False, "azimuth_deg": None, "reason": "no_data"},
            playback_reader=lambda: self.playback,
        )

    def enable(self):
        self.controller.set_enabled(True)
        self.controller.tick()
        self.controller.tick()

    def test_enable_starts_once_and_requires_running_observation(self):
        self.enable()
        self.controller.tick()
        self.assertEqual(self.transport.calls, ["start"])
        self.assertEqual(self.controller.snapshot()["state"], "tracking")
        self.assertIsNone(self.controller.snapshot()["localization"]["azimuth_deg"])

    def test_firmware_no_person_feedback_is_a_running_wait_state(self):
        self.enable()
        self.transport.data["feedback"] = 6
        self.controller.tick()
        value = self.controller.snapshot()
        self.assertEqual(value["state"], "tracking")
        self.assertEqual(value["reason"], "waiting_for_visual_target")
        self.assertFalse(value["sound_tracking_verified"])

    def test_firmware_person_present_feedback_remains_running(self):
        self.enable()
        self.transport.data["feedback"] = 5
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "tracking")
        self.assertEqual(self.controller.snapshot()["reason"], "tracking_visual_target")

    def test_playback_pauses_then_waits_for_tail_before_resuming(self):
        self.enable()
        with patch("head_tracking.time.monotonic", return_value=100):
            self.playback = True
            self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "playback")
        self.playback = False
        with patch("head_tracking.time.monotonic", return_value=100.4):
            self.controller.tick()
        self.assertTrue(self.transport.data["paused"])
        with patch("head_tracking.time.monotonic", return_value=101):
            self.controller.tick()
        self.assertFalse(self.transport.data["paused"])
        self.assertEqual(self.transport.calls, ["start", ("pause", True), ("pause", False)])

    def test_playback_before_start_does_not_create_moving_session(self):
        self.playback = True
        self.enable()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.controller.snapshot()["state"], "paused")

    def test_manual_pause_is_preserved_across_playback_changes(self):
        self.enable()
        self.controller.set_paused(True)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "user_paused")
        self.controller.set_paused(False)
        self.assertFalse(self.transport.data["paused"])

    def test_lost_playback_state_freezes_active_head(self):
        self.enable()
        self.controller.playback_reader = lambda: (_ for _ in ()).throw(RuntimeError("offline"))
        self.controller.tick()
        self.assertTrue(self.transport.data["paused"])
        self.assertEqual(self.controller.snapshot()["reason"], "playback_status_unavailable")

    def test_manual_head_command_freezes_synchronously(self):
        self.enable()
        self.controller.yield_head(10)
        self.assertTrue(self.transport.data["paused"])
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "other_head_command")

    def test_bounded_search_uses_vendor_head_only_and_stops_what_it_owns(self):
        original_start = self.transport.start_tracking
        def start_with_person(timeout=5):
            original_start(timeout)
            self.transport.data["feedback"] = 5
        self.transport.start_tracking = start_with_person
        self.controller.release_delay = 0

        result = self.controller.search_once(timeout=1)

        self.assertTrue(result["person_observed"])
        self.assertTrue(result["stop_confirmed"])
        self.assertLessEqual(result["started_mono"], result["completed_mono"])
        self.assertEqual(self.transport.calls, ["start", "stop"])
        self.assertTrue(self.controller.snapshot()["last_search"]["person_observed"])

    def test_bounded_search_borrows_persistent_session_without_stopping_it(self):
        self.transport.data.update(active=True, owns_session=True, feedback=5)
        self.controller.release_delay = 0

        result = self.controller.search_once(timeout=1)

        self.assertTrue(result["borrowed_session"])
        self.assertEqual(self.transport.calls, [])

    def test_emergency_stops_and_blocks_new_session(self):
        self.enable()
        self.observation["emergency"] = True
        self.controller.tick()
        self.controller.tick()
        self.assertEqual(self.transport.calls, ["start", "stop"])
        self.assertEqual(self.controller.snapshot()["state"], "blocked")

    def test_full_session_is_never_stopped_if_not_owned(self):
        self.transport.data["full_tracking_active"] = True
        self.enable()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.controller.snapshot()["reason"], "full_tracking_active")

    def test_missing_head_feedback_blocks_start(self):
        self.observation["ages"]["head"] = None
        self.enable()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.controller.snapshot()["state"], "blocked")

    def test_failed_start_is_latched_without_repeated_start(self):
        self.enable()
        self.transport.data["last_error"] = "sensor fault"
        with self.assertRaisesRegex(RuntimeError, "sensor fault"):
            self.controller.tick()
        self.controller._fault(RuntimeError("sensor fault"))
        self.controller.tick()
        self.assertFalse(self.controller.snapshot()["enabled"])
        self.assertEqual(self.transport.calls, ["start", "stop"])

    def test_lost_start_receipt_still_attempts_stop_instead_of_claiming_disabled(self):
        self.transport.data.update(pending_start=True, stop_confirmed=False)
        self.controller._fault(RuntimeError("start acceptance timed out"))
        self.assertEqual(self.transport.calls, ["stop"])
        self.assertEqual(self.controller.snapshot()["state"], "error")

    def test_disable_is_persistent_but_shutdown_preserves_preference(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preference.json"
            self.controller.preference_path = path
            self.enable()
            self.controller.close()
            loaded = HeadTrackingController(self.transport, lambda: self.observation,
                                             lambda: {}, preference_path=path)
            self.assertTrue(loaded.enabled)
            loaded.set_enabled(False)
            again = HeadTrackingController(self.transport, lambda: self.observation,
                                             lambda: {}, preference_path=path)
            self.assertFalse(again.enabled)


if __name__ == "__main__":
    unittest.main()
