import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sound_gaze import SoundGazeController


class Clock:
    def __init__(self):
        self.value = 10.0

    def __call__(self):
        return self.value


class SoundGazeTest(unittest.TestCase):
    def test_vendor_direction_moves_head_from_one_current_event(self):
        self.sound = {"recent_observation": {
            "available": True, "observation_id": "vendor-1", "azimuth_deg": 32,
            "age_ms": 25, "source": "vendor_kw_detect"}}
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.assertEqual((self.moves[0]["yaw"], self.moves[0]["pitch"]), (12, 25))

    def setUp(self):
        self.clock = Clock()
        self.sound = {"recent_observation": {"available": False}}
        self.pose = {"head_yaw": 0.0, "head_pitch": -28.0,
                     "ages": {"head": 0.05}, "fall_state": 0,
                     "emergency": False, "command": {}}
        self.control = {"approach_active": False, "head_owner": {}}
        self.playback = False
        self.moves = []
        self.controller = SoundGazeController(
            lambda: self.sound, lambda: self.pose,
            lambda **kwargs: self.moves.append(kwargs) or {"accepted": True},
            lambda: self.playback, lambda: self.control,
            {"enabled": True, "deadband_deg": 10, "max_step_deg": 12,
             "min_command_interval_seconds": .5, "pitch_command_deg": 25},
            clock=self.clock)

    def observation(self, identifier, angle, age=30):
        self.sound = {"recent_observation": {
            "available": True, "observation_id": identifier,
            "azimuth_deg": angle, "age_ms": age,
            "source": "cross_spectrum_fingerprint", "quality_score": .8}}

    def test_two_consistent_observations_issue_one_bounded_step(self):
        self.observation("a", 30)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "confirming")
        self.assertEqual(self.moves, [])
        self.observation("b", 35)
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(self.moves[0]["yaw"], 12)
        self.assertEqual(self.moves[0]["pitch"], 25)
        self.assertEqual(self.moves[0]["actor"], "sound_gaze")
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)

    def test_yaw_deadband_still_raises_head_once_and_stale_sound_stops(self):
        self.observation("a", 8)
        self.controller.tick()
        self.observation("b", 9)
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(self.moves[0]["yaw"], 9)
        self.assertEqual(self.moves[0]["pitch"], 25)
        self.observation("c", 30, age=900)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "waiting_for_sound")

    def test_playback_approach_and_yield_block_commands(self):
        self.observation("a", -30)
        self.controller.tick()
        self.playback = True
        self.observation("b", -32)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "playback")
        self.playback = False
        self.control["approach_active"] = True
        self.observation("c", -31)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "approach_active")
        self.control["approach_active"] = False
        self.controller.yield_head(5)
        self.observation("d", -30)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "other_head_command")
        self.assertEqual(self.moves, [])

    def test_inconsistent_or_behind_sound_never_moves(self):
        self.observation("a", 30)
        self.controller.tick()
        self.observation("b", -30)
        self.controller.tick()
        self.assertEqual(self.moves, [])
        self.assertEqual(self.controller.snapshot()["state"], "confirming")
        self.observation("c", 120)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "sound_behind_not_supported")

    def test_confirmed_target_continues_in_small_feedback_steps(self):
        controller = SoundGazeController(
            lambda: self.sound, lambda: self.pose,
            lambda **kwargs: self.moves.append(kwargs) or {"accepted": True},
            lambda: False, lambda: self.control,
            {"enabled": True, "poll_interval_seconds": .1, "deadband_deg": 4,
             "max_step_deg": 4, "min_command_interval_seconds": .1,
             "pitch_command_deg": 25}, clock=self.clock)
        self.observation("a", 30)
        controller.tick()
        self.observation("b", 30)
        controller.tick()
        self.assertEqual(self.moves[-1]["yaw"], 4)

        # The same localization frame remains fresh while head feedback moves.
        # Continue the trajectory without waiting for another confirmation pair.
        self.clock.value += .11
        self.pose["head_yaw"] = 4
        controller.tick()
        self.assertEqual(self.moves[-1]["yaw"], 8)
        self.assertEqual(len(self.moves), 2)
        self.assertEqual(controller.snapshot()["tracking_target"]["yaw_deg"], 30)

    def test_small_steps_advance_while_head_feedback_lags(self):
        controller = SoundGazeController(
            lambda: self.sound, lambda: self.pose,
            lambda **kwargs: self.moves.append(kwargs) or {"accepted": True},
            lambda: False, lambda: self.control,
            {"enabled": True, "poll_interval_seconds": .1, "deadband_deg": 4,
             "max_step_deg": 4, "min_command_interval_seconds": .1,
             "pitch_command_deg": 25}, clock=self.clock)
        self.observation("a", 30)
        controller.tick()
        self.observation("b", 30)
        controller.tick()

        # Vendor feedback still reports zero while the target trajectory is
        # already in flight.  Targets must advance instead of repeating 4.
        self.clock.value += .11
        controller.tick()
        self.clock.value += .11
        controller.tick()
        self.assertEqual([move["yaw"] for move in self.moves], [4, 8, 12])

    def test_production_target_is_one_continuous_vendor_motion_and_raises_head(self):
        controller = SoundGazeController(
            lambda: self.sound, lambda: self.pose,
            lambda **kwargs: self.moves.append(kwargs) or {"accepted": True},
            lambda: False, lambda: self.control,
            {"enabled": True, "poll_interval_seconds": .1, "deadband_deg": 4,
             "max_step_deg": 76, "min_command_interval_seconds": .1,
             "pitch_command_deg": -25}, clock=self.clock)
        self.observation("a", 30)
        controller.tick()
        self.observation("b", 30)
        controller.tick()
        self.assertEqual([(move["yaw"], move["pitch"]) for move in self.moves], [(30, -25)])

        # Stale feedback at the old pose must not cause repeated endpoint
        # publications; the vendor controller is already executing it.
        self.clock.value += .11
        controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(controller.snapshot()["reason"], "continuous_command_in_flight")


if __name__ == "__main__":
    unittest.main()
