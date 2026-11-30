"""No ROS/hardware: protocol, epoch cancellation and publication-only semantics."""
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from head_command import HeadCommand, HeadCommandError, TOPIC


class Audit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class HeadCommandTest(unittest.TestCase):
    def setUp(self):
        self.audit, self.sent = Audit(), []
        self.command = HeadCommand(self.audit, publisher=self.sent.append)

    def test_vendor_high_level_four_field_command_and_ack_is_not_pose(self):
        result = self.command.move(37.2, -25, timeout=1)
        self.assertEqual(TOPIC, "/ControlHeadMotion_topic")
        self.assertEqual(self.sent, [[372, -250, 100, 100]])
        self.assertTrue(result["submitted"])
        self.assertEqual(result["acceptance_scope"], "ros_publish_only")
        self.assertFalse(result["completion_confirmed"])
        self.assertFalse(result["physical_completion_confirmed"])
        self.assertEqual([r["event"] for r in self.audit.records],
                         ["head_command_request", "head_command_submitted"])

    def test_actor_is_recorded_for_shared_head_transport(self):
        self.command.move(5, 0, actor="sound_gaze")
        self.assertEqual(self.audit.records[0]["actor"], "sound_gaze")

    def test_startup_only_prepares_discovery_and_initializes_once(self):
        backend = mock.Mock()
        backend.ready.return_value = True
        with mock.patch("head_command._RosHeadPublisher", return_value=backend) as factory:
            command = HeadCommand(self.audit)
            command.start()
            command.start()
            factory.assert_called_once()
            backend.publish.assert_not_called()
            self.assertEqual(self.audit.records, [])
            command.move(0, 0)
            backend.publish.assert_called_once_with([0, 0, 100, 100])
            command.close()
            backend.close.assert_called_once()

    def test_bounds_nonfinite_and_boolean_rejected_before_publish(self):
        for yaw, pitch, timeout in [(38.1, 0, 1), (-38.1, 0, 1), (0, -33.1, 1),
                                     (0, 38.1, 1), (float("nan"), 0, 1),
                                     (0, float("inf"), 1), (True, 0, 1),
                                     (0, False, 1), (0, 0, 0), (0, 0, 5.1)]:
            with self.subTest(yaw=yaw, pitch=pitch, timeout=timeout):
                with self.assertRaises(HeadCommandError):
                    self.command.move(yaw, pitch, timeout)
        self.assertEqual(self.sent, [])

    def test_cancelled_command_has_no_late_background_publication(self):
        with self.assertRaises(HeadCommandError) as error:
            self.command.move(0, 0, cancelled=lambda: True)
        self.assertEqual(error.exception.code, "head_command_cancelled")
        self.assertEqual(self.sent, [])

    def test_final_epoch_check_and_publish_share_submission_lock(self):
        lock = threading.Lock()
        observed = []
        def cancelled():
            if lock.locked():
                observed.append("final_check")
            return False
        def publish(data):
            self.assertTrue(lock.locked())
            observed.append("publish")
        command = HeadCommand(self.audit, publisher=publish, submission_lock=lock)
        command.move(-38, 38, cancelled=cancelled)
        self.assertEqual(observed[-2:], ["final_check", "publish"])

    def test_cancellation_after_discovery_still_prevents_publish(self):
        state = {"cancelled": False}
        def ready():
            state["cancelled"] = True
            return True
        command = HeadCommand(self.audit, publisher=self.sent.append, ready=ready)
        with self.assertRaises(HeadCommandError):
            command.move(0, 0, cancelled=lambda: state["cancelled"])
        self.assertEqual(self.sent, [])

    def test_missing_subscriber_times_out_without_sending_or_worker(self):
        command = HeadCommand(self.audit, publisher=self.sent.append, ready=lambda: False)
        with self.assertRaises(HeadCommandError) as error:
            command.move(0, 0, timeout=.01)
        self.assertEqual(error.exception.code, "head_command_timeout")
        self.assertEqual(self.sent, [])

    def test_waiting_for_stop_lock_respects_cancellation(self):
        lock = threading.Lock()
        lock.acquire()
        command = HeadCommand(self.audit, publisher=self.sent.append, submission_lock=lock)
        try:
            with self.assertRaises(HeadCommandError) as error:
                command.move(0, 0, timeout=.01)
            self.assertEqual(error.exception.code, "head_command_timeout")
        finally:
            lock.release()
        self.assertEqual(self.sent, [])

    def test_transport_error_and_closed_transport_cannot_report_submission(self):
        def broken(_data):
            raise RuntimeError("publisher unavailable")
        command = HeadCommand(self.audit, publisher=broken)
        with self.assertRaisesRegex(RuntimeError, "publisher unavailable"):
            command.move(0, 0)
        self.assertEqual(self.audit.records[-1]["event"], "head_command_rejected")
        command.close()
        with self.assertRaises(HeadCommandError) as error:
            command.move(0, 0)
        self.assertEqual(error.exception.code, "head_command_closed")


if __name__ == "__main__":
    unittest.main()
