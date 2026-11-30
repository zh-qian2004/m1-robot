import sys
import threading
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from motion_sequence import MotionSequenceController


class FakeMotion:
    def __init__(self, phases=None):
        self.phases = list(phases or ["completed"])
        self.calls = []
        self.steps = []
        self.current = None
        self.called = threading.Event()

    def execute(self, step, actor, control_epoch, sequence_id, index):
        operation_id = f"operation-{index}"
        self.calls.append(step["action_id"])
        self.steps.append(dict(step))
        self.current = {"request_id": operation_id, "phase": self.phases[index]}
        self.called.set()
        return {"accepted": True, "operation_id": operation_id,
                "phase": self.phases[index]}

    def status(self):
        return {"command": dict(self.current or {})}


def wait_terminal(controller, timeout=1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = controller.snapshot()
        if snapshot.get("state") != "running":
            return snapshot
        time.sleep(0.005)
    raise AssertionError("sequence did not enter a terminal state")


class MotionSequenceTests(unittest.TestCase):
    def test_runs_steps_serially_after_confirmed_completion(self):
        motion = FakeMotion(["completed", "completed"])
        controller = MotionSequenceController(motion.execute, motion.status, .001)
        started = controller.start([
            {"action_id": "head_up"},
            {"action_id": "wave_hand"},
        ])
        result = wait_terminal(controller)

        self.assertTrue(started["accepted"])
        self.assertEqual(motion.calls, ["head_up", "wave_hand"])
        self.assertEqual(result["state"], "completed")
        self.assertTrue(result["completion_confirmed"])
        self.assertEqual([step["state"] for step in result["steps"]],
                         ["completed", "completed"])

    def test_failed_step_prevents_remaining_steps(self):
        motion = FakeMotion(["timed_out", "completed"])
        controller = MotionSequenceController(motion.execute, motion.status, .001)
        controller.start([
            {"action_id": "head_up"},
            {"action_id": "wave_hand"},
        ])
        result = wait_terminal(controller)

        self.assertEqual(motion.calls, ["head_up"])
        self.assertEqual(result["state"], "failed")
        self.assertFalse(result["completion_confirmed"])
        self.assertEqual(result["steps"][1]["state"], "pending")

    def test_cancel_marks_sequence_terminal_and_keeps_remaining_step_pending(self):
        motion = FakeMotion(["observing", "completed"])
        controller = MotionSequenceController(motion.execute, motion.status, .001)
        controller.start([
            {"action_id": "head_up"},
            {"action_id": "wave_hand"},
        ])
        self.assertTrue(motion.called.wait(.5))

        result = controller.cancel("user requested stop")

        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(motion.calls, ["head_up"])
        self.assertEqual(result["steps"][1]["state"], "pending")

    def test_preserves_bounded_move_duration_for_executor(self):
        motion = FakeMotion(["completed", "completed"])
        controller = MotionSequenceController(motion.execute, motion.status, .001)
        controller.start([
            {"action_id": "move_forward", "duration_ms": 700},
            {"action_id": "move_backward", "duration_ms": 800},
        ])
        wait_terminal(controller)

        self.assertEqual([step["duration_ms"] for step in motion.steps], [700, 800])


if __name__ == "__main__":
    unittest.main()
