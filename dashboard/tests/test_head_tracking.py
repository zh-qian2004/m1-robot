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
        def start_with_person(timeout=5, **kwargs):
            original_start(timeout, **kwargs)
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
        self.assertFalse(result["stop_confirmed"])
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


class HeadSweepTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.cancelled = False
        self.moves = []
        self.transport = FakeTransport()
        original_start = self.transport.start_tracking
        def start(timeout=5, **kwargs):
            original_start(timeout, **kwargs)
            self.transport.data.update(feedback=6, goal_id="our-goal")
        self.transport.start_tracking = start
        self.pose = {"head_yaw":0., "head_pitch":3., "ages":{"head":.02}}
        self.people = 1
        self.visible_yaw = 38.
        self.stale_capture = False
        self.fixed_frame = False
        self.controller = HeadTrackingController(self.transport, lambda:self.pose, lambda:{},
            playback_reader=lambda:False, head_move=self.move, search_vision=self.vision,
            clock=lambda:self.now, sleep=self.sleep)

    def sleep(self, duration):
        self.now += duration

    def move(self, *, yaw, pitch, timeout, cancelled):
        self.assertGreater(timeout, 0)
        self.assertFalse(cancelled())
        self.assertFalse(self.transport.data["active"], "HeadOnly must stop before manual head commands")
        self.moves.append((yaw,pitch,self.now))
        self.pose.update(head_yaw=yaw, head_pitch=pitch+3.)

    def vision(self):
        tracks = []
        if self.pose["head_yaw"] == self.visible_yaw:
            tracks = [{"label":"person", "track_id":str(i), "tracking_epoch":"epoch",
                       "track_state":"confirmed", "missed_frames":0} for i in range(self.people)]
        frame = {"source_frame_sequence":0 if self.fixed_frame else round(self.now*100),
                 "received_monotonic":self.now-.01, "tracks":tracks}
        if self.stale_capture:
            frame["source_capture_mono"] = 90.
        return {"available":True,"stale":False,"result":frame}

    def search(self, **kwargs):
        return self.controller.search_once(cancelled=lambda:self.cancelled, **kwargs)

    def test_vendor_success_does_not_sweep_or_fake_feedback(self):
        start = self.transport.start_tracking
        def found(timeout=5, **kwargs):
            start(timeout, **kwargs)
            self.transport.data["feedback"] = 5
        self.transport.start_tracking = found
        result = self.search()
        self.assertEqual(result["evidence_source"],"vendor_headonly")
        self.assertTrue(result["person_observed"])
        self.assertEqual(self.moves,[])

    def vendor_finds_person(self):
        start = self.transport.start_tracking
        def found(timeout=5, **kwargs):
            start(timeout, **kwargs)
            self.transport.data["feedback"] = 5
        self.transport.start_tracking = found

    def test_vendor_person_with_wrong_pitch_is_rechecked_after_delayed_correction(self):
        self.vendor_finds_person()
        self.pose.update(head_yaw=12.,head_pitch=-3.77)
        self.visible_yaw = 12.
        self.controller.search_pitch = 25.6
        self.controller.search_feedback_pitch = -28.2
        pending = []
        move = self.controller.head_move
        def delayed(**args):
            old_pitch = self.pose["head_pitch"]
            move(**args)
            self.pose["head_pitch"] = old_pitch
            pending[:] = [self.now+.7]
        def observe():
            if pending and self.now >= pending[0]:
                self.pose["head_pitch"] = -28.2
            return self.pose
        self.controller.head_move = delayed
        self.controller.observe = observe
        result = self.search()
        self.assertEqual([(yaw,pitch) for yaw,pitch,_ in self.moves],[(12.,25.6)])
        self.assertEqual(result["feedback"],5)
        self.assertTrue(result["vendor_person_observed"])
        self.assertTrue(result["pitch_correction_required"])
        self.assertEqual(result["evidence_source"],"bounded_head_sweep")
        self.assertTrue(result["person_observed"])
        evidence = result["sweep"]["visual_evidence"]
        self.assertGreaterEqual(evidence["head_settled_mono"],self.moves[0][2]+.7+.25)
        self.assertGreater(evidence["received_monotonic"],evidence["head_settled_mono"])
        self.assertEqual(evidence["head_pitch_deg"],-28.2)
        self.assertEqual(result["head_after"]["pitch"],-28.2)

    def test_stable_wrong_pitch_cannot_be_relabelled_as_vendor_or_sweep_success(self):
        for pitch in (-3.77,-27.59):
            with self.subTest(pitch=pitch):
                self.setUp()
                self.vendor_finds_person()
                self.visible_yaw = 0.
                self.controller.search_pitch = 25.6
                self.controller.search_feedback_pitch = -28.2
                self.pose["head_pitch"] = pitch
                move = self.controller.head_move
                def wrong_pitch(**args):
                    move(**args)
                    self.pose["head_pitch"] = pitch
                self.controller.head_move = wrong_pitch
                result = self.search()
                self.assertEqual(result["feedback"],5)
                self.assertFalse(result["person_observed"])
                self.assertIsNone(result["sweep"]["visual_evidence"])
                self.assertTrue(all(pose["reason"]=="head_not_settled" for pose in result["sweep"]["poses"]))
                self.assertFalse(result["sweep"]["restoration"]["confirmed"])
                self.assertEqual(self.moves[-1][:2],(0.,25.6))
                self.assertLessEqual(self.now,115.)

    def test_vendor_person_already_at_calibrated_pitch_needs_no_correction(self):
        self.vendor_finds_person()
        self.controller.search_feedback_pitch = -28.2
        self.pose["head_pitch"] = -28.0
        result = self.search()
        self.assertTrue(result["person_observed"])
        self.assertFalse(result["pitch_correction_required"])
        self.assertEqual(result["evidence_source"],"vendor_headonly")
        self.assertEqual(self.moves,[])

    def test_development_pitch_tolerance_accepts_mechanical_variation_only(self):
        for feedback,expected in ((-28.91,True),(-3.77,False)):
            with self.subTest(feedback=feedback):
                self.setUp()
                self.controller.search_pitch = 26.
                self.controller.search_feedback_pitch = -28.2
                self.controller.search_feedback_pitch_tolerance_deg = 1.
                move = self.controller.head_move
                def measured(**args):
                    move(**args)
                    self.pose["head_pitch"] = feedback
                self.controller.head_move = measured
                result = self.search()
                self.assertEqual(result["person_observed"],expected)
                self.assertEqual(result["sweep"]["feedback_pitch_tolerance_deg"],1.)
                if expected:
                    self.assertEqual(result["sweep"]["visual_evidence"]["head_pitch_deg"],feedback)
                else:
                    self.assertIsNone(result["sweep"]["visual_evidence"])

    def test_vendor_pitch_correction_uses_configured_tolerance(self):
        self.vendor_finds_person()
        self.controller.search_feedback_pitch = -28.2
        self.controller.search_feedback_pitch_tolerance_deg = 1.
        self.pose["head_pitch"] = -28.91
        result = self.search()
        self.assertTrue(result["person_observed"])
        self.assertFalse(result["pitch_correction_required"])
        self.assertEqual(self.moves,[])

    def test_pitch_tolerance_cannot_disable_pitch_check(self):
        for tolerance in (0,-1,2.01,float("inf"),True):
            with self.subTest(tolerance=tolerance):
                with self.assertRaisesRegex(ValueError,"tolerance"):
                    HeadTrackingController(self.transport,lambda:self.pose,lambda:{},
                        search_feedback_pitch_tolerance_deg=tolerance)

    def test_vendor_person_at_wrong_pitch_without_adapter_stays_unavailable(self):
        self.vendor_finds_person()
        self.controller.search_feedback_pitch = -28.2
        self.controller.head_move = None
        result = self.search()
        self.assertFalse(result["person_observed"])
        self.assertEqual(result["reason"],"head_pitch_correction_required")
        self.assertEqual(self.moves,[])

    def test_stop_during_pitch_correction_never_falls_back_to_old_vendor_hit(self):
        self.vendor_finds_person()
        self.controller.search_feedback_pitch = -28.2
        move = self.controller.head_move
        def stop_after_move(**args):
            move(**args)
            self.cancelled = True
        self.controller.head_move = stop_after_move
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertFalse(self.controller.last_search["person_observed"])
        self.assertTrue(self.controller.last_search["vendor_person_observed"])
        self.assertEqual(len(self.moves),1)

    def test_sweep_finds_side_person_with_original_feedback_and_fresh_pose(self):
        result = self.search()
        self.assertEqual(self.transport.calls,["start","stop"])
        self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.])
        self.assertEqual(result["evidence_source"],"bounded_head_sweep")
        self.assertEqual(result["feedback"],6)
        self.assertTrue(result["completed"])
        self.assertTrue(result["person_observed"])
        evidence = result["sweep"]["visual_evidence"]
        self.assertGreater(evidence["received_monotonic"],evidence["head_settled_mono"])
        self.assertEqual(evidence["head_yaw_deg"],38.)
        self.assertEqual(result["head_after"]["yaw"],38.)
        self.assertFalse(result["sweep"]["restoration"]["attempted"])
        self.assertLessEqual(result["elapsed_ms"],15000.)

    def test_ambiguous_or_stale_frames_fail_and_restore_center(self):
        for field,value in (("people",2),("stale_capture",True),("fixed_frame",True)):
            with self.subTest(field=field):
                self.setUp()
                setattr(self,field,value)
                result = self.search()
                self.assertFalse(result["person_observed"])
                self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.,0.])
                self.assertTrue(result["sweep"]["restoration"]["confirmed"])
                self.assertLessEqual(self.now,115.)

    def test_stop_during_sweep_never_sends_next_pose_or_restore(self):
        move = self.controller.head_move
        def stop_after_move(**args):
            move(**args)
            self.cancelled = True
        self.controller.head_move = stop_after_move
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertEqual(len(self.moves),1)
        self.assertEqual(self.transport.calls,["start","stop"])
        self.assertEqual(self.controller.last_search["reason"],"cancelled")
        self.assertFalse(self.controller.last_search["sweep"]["restoration"]["attempted"])

    def test_stop_during_vendor_search_stops_only_owned_goal_without_sweep(self):
        self.controller.search_sleep = lambda duration: (self.sleep(duration), setattr(self,"cancelled",self.now>102))
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertEqual(self.transport.calls,["start","stop"])
        self.assertEqual(self.moves,[])

    def test_changed_goal_is_never_stopped_or_replaced(self):
        snapshot = self.transport.snapshot
        def replaced():
            if self.transport.data["active"] and self.now>102:
                self.transport.data["goal_id"] = "other-goal"
            return snapshot()
        self.transport.snapshot = replaced
        with self.assertRaisesRegex(RuntimeError,"ownership changed"):
            self.search()
        self.assertEqual(self.transport.calls,["start"])
        self.assertEqual(self.moves,[])

    def test_borrowed_session_is_not_stopped_or_swept(self):
        self.transport.data.update(active=True,owns_session=True,feedback=6,goal_id="policy-goal")
        result = self.search()
        self.assertTrue(result["borrowed_session"])
        self.assertFalse(result["stop_confirmed"])
        self.assertEqual(self.transport.calls,[])
        self.assertEqual(self.moves,[])

    def test_external_unowned_session_is_not_replaced(self):
        self.transport.data.update(active=True,owns_session=False,feedback=6,goal_id="external")
        with self.assertRaisesRegex(RuntimeError,"External HeadOnly"):
            self.search()
        self.assertEqual(self.transport.calls,[])
        self.assertEqual(self.moves,[])

    def test_short_budget_does_not_start_sweep_without_recovery_budget(self):
        result = self.search(timeout=3)
        self.assertFalse(result["person_observed"])
        self.assertEqual(self.moves,[])
        self.assertLessEqual(self.now,103.)

    def test_early_sweep_failure_caps_reset_publication_budget(self):
        move = self.controller.head_move
        budgets = []
        def bounded_move(**args):
            self.assertLessEqual(args["timeout"],5.)
            budgets.append(args["timeout"])
            return move(**args)
        def failing_vision():
            if self.moves:
                raise RuntimeError("vision read failed")
            return self.vision()
        self.controller.head_move = bounded_move
        self.controller.search_vision = failing_vision
        with self.assertRaisesRegex(RuntimeError,"vision read failed"):
            self.search()
        self.assertEqual(len(self.moves),2)
        self.assertEqual(self.moves[-1][0],0.)
        self.assertEqual(budgets[-1],5.)
        self.assertTrue(self.controller.last_search["sweep"]["restoration"]["confirmed"])

    def test_shutdown_prevents_start(self):
        self.controller.stopping.set()
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertEqual(self.transport.calls,[])

    def test_unconfirmed_vendor_stop_does_not_sweep(self):
        self.transport.stop_tracking = lambda timeout:self.transport.calls.append("unconfirmed_stop")
        with self.assertRaisesRegex(RuntimeError,"stop did not release"):
            self.search()
        self.assertEqual(self.moves,[])
        self.assertFalse(self.controller.last_search["stop_confirmed"])

    def test_unchanged_or_stale_head_feedback_cannot_lock_person(self):
        for fault in ("unchanged", "stale"):
            with self.subTest(fault=fault):
                self.setUp()
                self.visible_yaw = 0.
                move = self.controller.head_move
                def unavailable(**args):
                    move(**args)
                    if fault == "unchanged":
                        self.pose["head_yaw"] = 20.
                    else:
                        self.pose["ages"]["head"] = .7
                self.controller.head_move = unavailable
                result = self.search()
                self.assertFalse(result["person_observed"])
                self.assertFalse(result["sweep"]["restoration"]["confirmed"])
                self.assertLessEqual(self.now,115.)

    def test_playback_tail_is_required_before_vendor_start(self):
        self.controller.playback_reader = lambda:self.now<101.
        result = self.search()
        self.assertGreaterEqual(result["sweep"]["poses"][0]["sent_mono"],106.)
        self.assertEqual(self.transport.calls,["start","stop"])

    def test_playback_resuming_in_sweep_prevents_further_commands(self):
        self.controller.playback_reader = lambda:bool(self.moves)
        with self.assertRaisesRegex(RuntimeError,"Playback resumed"):
            self.search()
        self.assertEqual(len(self.moves),1)


if __name__ == "__main__":
    unittest.main()
