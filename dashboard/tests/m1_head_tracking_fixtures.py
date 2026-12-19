import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from head_tracking import HeadTrackingController


class FakeTransport:
    def __init__(self):
        self.data = {"ready": True, "active": False, "owns_session": False,
                     "paused": False, "feedback": None, "last_error": None}
        self.calls = []

    def snapshot(self):
        return dict(self.data)

    def start_tracking(self, timeout=5, *, cancelled=None):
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


class HeadTrackingTestBase(unittest.TestCase):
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
