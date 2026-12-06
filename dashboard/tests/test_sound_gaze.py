import sys
import tempfile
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
    def setUp(self):
        self.clock = Clock()
        self.sound = {"recent_observation": {"available": False}}
        self.pose = {"head_yaw": 0.0, "head_pitch": -28.0,
                     "ages": {"head": 0.05}, "fall_state": 0,
                     "emergency": False, "command": {}}
        self.control = {"approach_state": "idle", "head_owner": {}, "fullplan_owner": {}}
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

    def speaker_event(self, speaker="target", angle=30):
        return {
            "type": "speaker.identity.localized_candidate",
            "status": "candidate",
            "speaker_id": speaker,
            "audio_timing_source": "alsa_shared_capture",
            "audio_end_captured_mono": self.clock.value - .03,
            "window_id": f"array:{self.clock.value - .03:.9f}",
            "azimuth_deg": angle,
            "confidence": .61,
        }

    def test_selected_voice_uses_its_window_and_ignores_generic_doa_and_other_people(self):
        self.controller.max_step_deg = 76
        self.controller.set_target_speaker("target")
        self.clock.value += .2
        for identifier in ("left-1", "left-2"):
            self.observation(identifier, -31)
            self.controller.tick()
        self.controller.observe_speaker(self.speaker_event(speaker="other"))
        self.controller.observe_speaker({**self.speaker_event(), "status": "unknown"})
        self.controller.observe_speaker({**self.speaker_event(), "type": "speaker.identity"})
        self.assertEqual(self.moves, [])

        event = self.speaker_event(angle=42)
        self.controller.observe_speaker(event)
        self.assertEqual([m["yaw"] for m in self.moves], [38.])
        self.clock.value += .6
        self.controller.observe_speaker(event)
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(self.controller.snapshot()["last_command"]["sound"]["id"], event["window_id"])

    def test_target_change_requires_new_voice_and_preserves_playback_gate(self):
        self.clock.value += .03
        previous = self.speaker_event()
        self.controller.set_target_speaker("target")
        self.controller.observe_speaker(previous)
        self.clock.value += 1.
        self.controller.observe_speaker({**self.speaker_event(), "audio_end_captured_mono": 10.1})
        self.playback = True
        self.controller.observe_speaker(self.speaker_event())
        self.assertEqual(self.controller.snapshot()["reason"], "playback")
        self.assertEqual(self.moves, [])

        self.controller.set_target_speaker(None)
        self.clock.value += 1.
        self.playback = False
        self.observation("again-1", -25)
        self.controller.tick()
        self.observation("again-2", -26)
        self.controller.tick()
        self.assertEqual([m["yaw"] for m in self.moves], [-12.])

    def test_selected_voice_requires_point_45_and_uses_one_matching_window(self):
        self.controller.set_target_speaker("target")
        self.assertEqual(self.controller.snapshot()["config"]["target_speaker_min_score"], .45)

        for confidence in (.4145, .4499):
            self.clock.value += .2
            self.controller.observe_speaker({**self.speaker_event(), "confidence": confidence})
        self.assertEqual(self.moves, [])

        self.clock.value += .2
        self.controller.observe_speaker({**self.speaker_event(), "confidence": .45})
        self.assertEqual(len(self.moves), 1)

    def test_selected_target_is_persisted_and_can_be_cleared(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sound_gaze.json"

            def controller():
                return SoundGazeController(lambda: {}, lambda: {}, None, lambda: False, lambda: {},
                                           preference_path=path, clock=self.clock)

            controller().set_target_speaker("target")
            self.assertEqual(controller().snapshot()["target_speaker_id"], "target")
            controller().set_target_speaker(None)
            self.assertIsNone(controller().snapshot()["target_speaker_id"])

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

    def test_playback_fullplan_and_yield_block_commands(self):
        self.observation("a", -30)
        self.controller.tick()
        self.playback = True
        self.observation("b", -32)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "playback")
        self.playback = False
        self.control["approach_state"] = "starting"
        self.observation("c", -31)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "fullplan_starting_or_active")
        self.control["approach_state"] = "idle"
        self.controller.yield_head(5)
        self.observation("d", -30)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "other_head_command")
        self.assertEqual(self.moves, [])

    def test_acquiring_keeps_gaze_active_until_fullplan_owns_head(self):
        self.control["approach_state"] = "acquiring"
        self.observation("a", 30)
        self.controller.tick()
        self.observation("b", 32)
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.control["fullplan_owner"] = {"pending_start": True}
        self.observation("c", 31)
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "vendor_head_owner")
        self.assertEqual(len(self.moves), 1)

    def test_feedback_gap_resumes_same_fresh_observation(self):
        self.observation("a", 30)
        self.controller.tick()
        self.observation("b", 32)
        self.controller.tick()
        self.assertEqual(len(self.moves), 1)
        self.pose["ages"]["head"] = .6
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "head_feedback_unavailable")
        self.pose["ages"]["head"] = .05
        self.pose["head_yaw"] = 12
        self.clock.value += .6
        self.controller.tick()
        self.assertEqual(len(self.moves), 2)

    def test_search_release_preserves_other_head_yield(self):
        search = self.controller.yield_head(19)
        manual = self.controller.yield_head(30)
        self.controller.release_head(search)
        self.assertTrue(self.controller.snapshot()["yielded"])
        self.controller.release_head(manual)
        self.assertFalse(self.controller.snapshot()["yielded"])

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
