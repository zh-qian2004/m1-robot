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

    def test_sweep_ignores_lost_tracker_history_beside_one_visible_person(self):
        original = self.controller.search_vision
        def with_history():
            data = original()
            if data["result"]["tracks"]:
                data["result"]["tracks"].extend([
                    {"label":"person", "track_id":"lost", "tracking_epoch":"epoch",
                     "track_state":"lost", "missed_frames":4},
                    {"label":"person", "track_id":"tentative", "tracking_epoch":"epoch",
                     "track_state":"tentative", "missed_frames":0},
                ])
            return data
        self.controller.search_vision = with_history

        result = self.search()

        self.assertTrue(result["person_observed"])
        self.assertEqual(result["evidence_source"],"bounded_head_sweep")
        self.assertEqual(result["sweep"]["visual_evidence"]["track_id"],"0")

    def test_two_independent_fresh_empty_frames_advance_pose_and_restore(self):
        self.people = 0
        result = self.search()
        self.assertFalse(result["person_observed"])
        self.assertEqual(result["feedback"],6)
        self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.,0.])
        self.assertEqual(result["sweep"]["unvisited_yaws_deg"],[])
        for pose in result["sweep"]["poses"]:
            self.assertEqual(pose["reason"],"fresh_empty_frames")
            first,second = pose["empty_frames"]
            self.assertGreater(first["received_monotonic"],pose["head_settled_mono"])
            self.assertGreater(second["received_monotonic"],first["received_monotonic"])
            self.assertNotEqual(second["source_frame_sequence"],first["source_frame_sequence"])
            self.assertLess(pose["completed_mono"]-pose["sent_mono"],3.)
        self.assertTrue(result["sweep"]["restoration"]["confirmed"])
        self.assertLessEqual(self.now,115.)

    def test_center_transient_restarts_stability_and_discards_old_empty_frame(self):
        self.people = 0
        center_reads = []
        def transient():
            data = self.vision()
            if len(self.moves) == 2:
                center_reads.append(self.now)
                if len(center_reads) == 2:
                    # A fresh first empty frame arrives just before the servo
                    # shifts within its command envelope but beyond stability.
                    self.pose["head_yaw"] += 1.5
            return data
        self.controller.search_vision = transient
        result = self.search()
        self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.,0.])
        center = result["sweep"]["poses"][1]
        self.assertEqual(center["resettle_count"],1)
        self.assertEqual(center["last_resettle_reason"],"head_changed_after_settle")
        self.assertEqual(center["reason"],"fresh_empty_frames")
        self.assertGreater(center["head_settled_mono"],center_reads[1])
        self.assertTrue(all(frame["received_monotonic"] > center["head_settled_mono"]
                            for frame in center["empty_frames"]))
        self.assertTrue(result["sweep"]["restoration"]["confirmed"])
        self.assertLessEqual(self.now,115.)

    def test_person_hit_followed_by_transient_requires_new_person_evidence(self):
        reads = []
        def transient():
            data = self.vision()
            if len(self.moves) == 1:
                reads.append(self.now)
                data["result"]["tracks"] = [{"label":"person","track_id":"old" if len(reads)<=2 else "new",
                    "track_state":"confirmed","missed_frames":0}]
                if len(reads) == 2:
                    self.pose["head_yaw"] += 1.5
            return data
        self.controller.search_vision = transient
        result = self.search()
        self.assertTrue(result["person_observed"])
        self.assertEqual(len(self.moves),1)
        pose = result["sweep"]["poses"][0]
        self.assertEqual(pose["resettle_count"],1)
        evidence = result["sweep"]["visual_evidence"]
        self.assertEqual(evidence["track_id"],"new")
        self.assertGreater(evidence["head_settled_mono"],reads[1])
        self.assertGreater(evidence["received_monotonic"],evidence["head_settled_mono"])

    def test_unsettled_transient_uses_only_original_pose_deadline(self):
        self.people = 0
        reads = []
        def transient():
            data = self.vision()
            if len(self.moves) == 1:
                reads.append(self.now)
                if len(reads) == 2:
                    self.pose["head_yaw"] += 5.
            return data
        self.controller.search_vision = transient
        result = self.search()
        first = result["sweep"]["poses"][0]
        self.assertEqual(first["resettle_count"],1)
        self.assertEqual(first["reason"],"head_not_restabilized")
        self.assertAlmostEqual(self.moves[1][2]-self.moves[0][2],3.,places=5)
        self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.,0.])
        self.assertTrue(result["sweep"]["restoration"]["confirmed"])
        self.assertLessEqual(self.now,115.)

    def test_stop_during_restabilization_does_not_send_another_command(self):
        reads = []
        drift_at = []
        def transient():
            data = self.vision()
            if self.moves:
                reads.append(self.now)
                if len(reads)==2:
                    self.pose["head_yaw"] += 1.5
                    drift_at.append(self.now)
            return data
        def observe():
            if drift_at and self.now >= drift_at[0]+.1:
                self.cancelled = True
            return self.pose
        self.controller.search_vision = transient
        self.controller.observe = observe
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertEqual(len(self.moves),1)
        self.assertFalse(self.controller.last_search["sweep"]["restoration"]["attempted"])

    def test_unknown_or_repeated_frames_do_not_advance_as_empty(self):
        for fault in ("stale","duplicate","same_stamp","missing_tracks","missing_stale",
                      "null_tracks","unconfirmed_person","multiple_people","old_capture"):
            with self.subTest(fault=fault):
                self.setUp()
                self.people = 0
                fixed_stamp = []
                def uncertain():
                    data = self.vision()
                    frame = data["result"]
                    if fault == "stale":
                        data["stale"] = True
                    elif fault == "duplicate":
                        frame["source_frame_sequence"] = 1 if self.moves else 0
                    elif fault == "same_stamp" and self.moves:
                        if self.now-self.moves[0][2] > .3 and not fixed_stamp:
                            fixed_stamp.append(self.now-.01)
                        frame["received_monotonic"] = fixed_stamp[0] if fixed_stamp else self.now-.01
                    elif fault == "missing_tracks":
                        frame.pop("tracks")
                    elif fault == "missing_stale":
                        data.pop("stale")
                    elif fault == "null_tracks":
                        frame["tracks"] = None
                    elif fault in ("unconfirmed_person","multiple_people"):
                        frame["tracks"] = [{"label":"person","track_id":"uncertain",
                            "track_state":"tentative","missed_frames":0}]
                        if fault == "multiple_people":
                            frame["tracks"].append({"label":"person","track_id":"other"})
                    elif fault == "old_capture":
                        frame["source_capture_mono"] = 99.
                    return data
                self.controller.search_vision = uncertain
                result = self.search()
                self.assertTrue(all(pose["reason"] != "fresh_empty_frames" for pose in result["sweep"]["poses"]))
                self.assertGreaterEqual(self.moves[1][2]-self.moves[0][2],3.)
                self.assertFalse(result["person_observed"])
                self.assertLessEqual(self.now,115.)

    def test_unknown_between_empty_frames_breaks_consecutive_empty_evidence(self):
        reads = []
        def interrupted():
            data = self.vision()
            frame = data["result"]
            if not self.moves:
                return data
            reads.append(self.now)
            frame["source_frame_sequence"] = len(reads)
            # Read 1 predates settling. Fresh empty -> unknown -> fresh empty
            # must not stop observing before the subsequent confirmed person.
            if len(reads) == 3:
                frame.pop("tracks")
            elif len(reads) >= 5:
                frame["tracks"] = [{"label":"person","track_id":"late-person",
                    "track_state":"confirmed","missed_frames":0}]
            else:
                frame["tracks"] = []
            return data
        self.controller.search_vision = interrupted
        result = self.search()
        self.assertTrue(result["person_observed"])
        self.assertEqual(len(self.moves),1)
        self.assertEqual(result["sweep"]["visual_evidence"]["track_id"],"late-person")

    def test_measured_pose_delays_and_slow_playback_reads_leave_time_for_both_sides(self):
        self.people = 0
        pending = []
        def slow_playback():
            self.sleep(.28)  # Slower than the old 0.25-second polling interval.
            return False
        move = self.controller.head_move
        def delayed_move(**args):
            old = dict(self.pose)
            move(**args)
            self.pose.update(old)
            # Real search.json settles its first pose in 1.96 s and center in
            # 1.17 s. These travel delays plus the unchanged stability window
            # approximate that evidence without requiring new robot sampling.
            pending[:] = [self.now+(1.7 if len(self.moves)==1 else .9),args["yaw"],args["pitch"]+3.]
        def observed():
            if pending and self.now >= pending[0]:
                self.pose.update(head_yaw=pending[1],head_pitch=pending[2])
                pending.clear()
            return self.pose
        def frames():
            data = self.vision()
            data["result"].update(source_frame_sequence=int(self.now*10),
                                  received_monotonic=int(self.now*10)/10-.01)
            return data
        self.controller.head_move = delayed_move
        self.controller.observe = observed
        self.controller.search_vision = frames
        self.controller.playback_reader = slow_playback
        result = self.search()
        self.assertEqual([pose[0] for pose in self.moves],[-38.,0.,38.,0.])
        self.assertEqual(result["sweep"]["unvisited_yaws_deg"],[])
        self.assertTrue(all(pose["reason"]=="fresh_empty_frames" for pose in result["sweep"]["poses"]))
        self.assertTrue(result["sweep"]["restoration"]["confirmed"])
        self.assertLessEqual(self.now,115.)

    def test_stop_on_empty_confirmation_prevents_next_pose_and_reset(self):
        self.people = 0
        reads = []
        def stop_on_empty():
            data = self.vision()
            if self.moves:
                reads.append(self.now)
                if len(reads) == 3:
                    self.cancelled = True
            return data
        self.controller.search_vision = stop_on_empty
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.search()
        self.assertEqual(len(self.moves),1)
        self.assertFalse(self.controller.last_search["sweep"]["restoration"]["attempted"])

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


class VisualFastPathTest(unittest.TestCase):
    def test_visible_person_wrong_pitch_keeps_yaw_and_skips_vendor_search(self):
        self.f.pose.update(head_yaw=28., head_pitch=20.)
        self.f.visible_yaw = 28.
        def move(**kwargs):
            self.f.move(**kwargs)
            self.f.pose["head_pitch"] = -28.2
        self.f.controller.head_move = move
        result = self.f.search()
        self.assertTrue(result["person_observed"])
        self.assertEqual(result["evidence_source"], "current_view_visual")
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual([item[:2] for item in self.f.moves], [(28., 25.)])
        self.assertGreater(result["visual_evidence"]["received_monotonic"], self.f.moves[0][2])

    def setUp(self):
        self.f = HeadSweepTest()
        self.f.setUp()
        self.f.pose["head_pitch"] = -28.2
        self.f.visible_yaw = 0.
        self.f.controller.search_pitch = 25.
        self.f.controller.search_feedback_pitch = -28.2
        original = self.f.vision
        def vision():
            result = original()
            result["result"]["tracking_epoch"] = "epoch"
            return result
        self.vision = vision
        self.f.controller.search_vision = vision

    def concurrent(self, after_stop=None):
        def vision():
            result = self.vision()
            if not self.f.transport.calls or self.f.now < 101.3:
                result["result"]["tracks"] = []
            if "stop" in self.f.transport.calls and after_stop:
                after_stop(result)
            return result
        self.f.controller.search_vision = vision

    def test_current_view_runs_during_quiet_without_start_or_head_command(self):
        result = self.f.search()
        self.assertEqual(result["evidence_source"], "current_view_visual")
        self.assertTrue(result["completed"] and result["person_observed"] and result["stop_confirmed"])
        self.assertFalse(result["vendor_started"])
        self.assertFalse(result["vendor_person_observed"])
        self.assertIsNone(result["feedback"])
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])
        self.assertLess(result["elapsed_ms"], 2000)
        self.assertEqual(result["timings"]["vendor_ms"], 0)
        self.assertGreaterEqual(result["timings"]["quiet_ms"], 800)
        evidence = result["visual_evidence"]
        self.assertGreater(evidence["head_settled_mono"], result["started_mono"])
        self.assertGreater(evidence["received_monotonic"], evidence["head_settled_mono"])

    def test_current_view_selects_person_nearest_center_without_starting_vendor_search(self):
        def vision():
            result = self.vision()
            people = result["result"]["tracks"]
            if people:
                people[0]["bbox_normalized"] = {"x1": .1, "y1": .3, "x2": .3, "y2": .7}
                people.append({**people[0], "track_id": 99,
                               "bbox_normalized": {"x1": .4, "y1": .3, "x2": .6, "y2": .7}})
            return result

        self.f.controller.search_vision = vision
        result = self.f.search()
        self.assertEqual(result["evidence_source"], "current_view_visual")
        self.assertEqual(result["visual_evidence"]["track_id"], 99)
        self.assertEqual(result["visual_evidence"]["person_selection"], "image_center")
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_current_view_only_accepts_stable_current_pitch_without_moving_head(self):
        self.f.pose["head_pitch"] = 12.
        result = self.f.search(current_view_only=True)
        self.assertTrue(result["person_observed"])
        self.assertEqual(result["evidence_source"], "current_view_visual")
        self.assertEqual(result["visual_evidence"]["head_pitch_deg"], 12.)
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_current_view_only_waits_for_frame_after_head_settles(self):
        def sparse_vision():
            result = self.vision()
            # Reproduce the live failure: the last frame before the quiet
            # timer expires arrived just before the head stability marker.
            received = min(self.f.now-.01, 100.2) if self.f.now < 101. else 101.
            result["result"].update(
                source_frame_sequence=round(received*100),
                received_monotonic=received,
            )
            return result

        self.f.controller.search_vision = sparse_vision
        result = self.f.search(current_view_only=True)

        self.assertTrue(result["person_observed"])
        self.assertGreaterEqual(result["visual_evidence"]["received_monotonic"], 101.)
        self.assertGreater(result["visual_evidence"]["received_monotonic"],
                           result["visual_evidence"]["head_settled_mono"])
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_current_view_only_failure_never_starts_vendor_or_sweep(self):
        self.f.people = 0
        self.f.transport.data.update(active=True, owns_session=False,
                                     full_tracking_active=True)
        result = self.f.search(current_view_only=True)
        self.assertTrue(result["completed"])
        self.assertFalse(result["person_observed"])
        self.assertEqual(result["reason"], "current_view_person_unavailable")
        self.assertFalse(result["vendor_started"])
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_visual_hit_while_vendor_feedback_still_six_stops_and_revalidates(self):
        self.concurrent()
        result = self.f.search()
        self.assertEqual(result["evidence_source"], "vendor_concurrent_visual")
        self.assertEqual(result["feedback"], 6)
        self.assertFalse(result["vendor_person_observed"])
        self.assertTrue(result["vendor_started"] and result["stop_confirmed"])
        self.assertEqual(self.f.transport.calls, ["start", "stop"])
        self.assertEqual(self.f.moves, [])
        self.assertLess(result["elapsed_ms"], 6000)
        self.assertGreater(result["timings"]["post_stop_visual_ms"], 250)
        self.assertGreater(result["visual_evidence"]["head_settled_mono"], 101.3)

    def stop_resets_pitch(self, *, delay=0., travel=.7, correction_fault=None):
        """Model actual firmware Stop: restore neutral pitch after ACK."""
        stop = self.f.transport.stop_tracking
        pending = {}
        def reset(timeout):
            stop(timeout)
            pending.update(reset_at=self.f.now+delay)
        def observe():
            if "reset_at" in pending and self.f.now >= pending["reset_at"]:
                self.f.pose["head_pitch"] = -4.21
                del pending["reset_at"]
            if "correct_at" in pending and self.f.now >= pending["correct_at"]:
                self.f.pose["head_pitch"] = -28.2
                del pending["correct_at"]
            return self.f.pose
        move = self.f.controller.head_move
        def correct(**args):
            before = observe()["head_pitch"]
            move(**args)
            self.f.pose["head_pitch"] = before
            pending["correct_at"] = self.f.now+travel
            if correction_fault:
                correction_fault()
        self.f.transport.stop_tracking = reset
        self.f.controller.observe = observe
        self.f.controller.head_move = correct
        return pending

    def test_native_stop_pitch_reset_is_corrected_once_and_relocks_same_person(self):
        for delay in (0.,.2):
            with self.subTest(reset_delay=delay):
                self.setUp()
                self.concurrent()
                self.stop_resets_pitch(delay=delay)
                result = self.f.search()
                self.assertTrue(result["completed"] and result["person_observed"])
                self.assertEqual(result["evidence_source"],"vendor_concurrent_visual")
                self.assertEqual(result["feedback"],6)
                self.assertEqual(self.f.transport.calls,["start","stop"])
                self.assertEqual([(yaw,pitch) for yaw,pitch,_ in self.f.moves],[(0.,25.)])
                correction = result["post_stop_correction"]
                self.assertTrue(correction["attempted"] and correction["confirmed"])
                self.assertEqual(correction["head_before"]["pitch"],-4.21)
                self.assertEqual(correction["head_after"]["pitch"],-28.2)
                evidence = result["visual_evidence"]
                self.assertEqual(evidence["track_id"],"0")
                self.assertEqual(evidence["tracking_epoch"],"epoch")
                self.assertGreater(evidence["received_monotonic"],evidence["head_settled_mono"])
                self.assertGreaterEqual(evidence["head_settled_mono"],self.f.moves[0][2]+.7+.25)
                self.assertLess(result["elapsed_ms"],6000)
                self.assertIsNone(result["sweep"])

    def test_correction_preserves_candidate_yaw_instead_of_sweeping(self):
        self.f.pose["head_yaw"] = self.f.visible_yaw = 12.
        self.concurrent()
        self.stop_resets_pitch()
        result = self.f.search()
        self.assertEqual(self.f.moves[0][:2],(12.,25.))
        self.assertEqual(result["visual_evidence"]["head_yaw_deg"],12.)

    def test_post_correction_changed_stale_or_missing_person_never_rebinds(self):
        for fault in ("identity","epoch","stale","missing"):
            with self.subTest(fault=fault):
                self.setUp()
                def corrupt(result):
                    if fault == "identity": result["result"]["tracks"][0]["track_id"] = "other"
                    if fault == "epoch":
                        result["result"]["tracking_epoch"] = "other"
                        result["result"]["tracks"][0]["tracking_epoch"] = "other"
                    if fault == "stale": result["result"]["received_monotonic"] = 101.2
                    if fault == "missing": result["result"]["tracks"] = []
                self.concurrent(corrupt)
                self.stop_resets_pitch()
                with self.assertRaisesRegex(RuntimeError,"changed after stopping|unavailable after stopping"):
                    self.f.search()
                result = self.f.controller.last_search
                self.assertFalse(result["person_observed"])
                self.assertFalse(result["post_stop_correction"]["confirmed"])
                self.assertIsNone(result["sweep"])
                self.assertEqual(len(self.f.moves),1)
                self.assertEqual(self.f.transport.calls,["start","stop"])
                self.assertLessEqual(self.f.now,115.)

    def test_stop_or_external_owner_during_reset_prevents_correction(self):
        for fault in ("cancel","owner"):
            with self.subTest(fault=fault):
                self.setUp()
                self.concurrent()
                self.stop_resets_pitch(delay=.1)
                observe = self.f.controller.observe
                def changed():
                    result = observe()
                    if result["head_pitch"] == -4.21:
                        if fault == "cancel": self.f.cancelled = True
                        else: self.f.transport.data.update(active=True,owns_session=False,goal_id="foreign")
                    return result
                self.f.controller.observe = changed
                with self.assertRaisesRegex(RuntimeError,"cancelled|ownership changed"):
                    self.f.search()
                self.assertEqual(self.f.moves,[])
                self.assertEqual(self.f.transport.calls,["start","stop"])

    def test_stop_during_correction_does_not_reset_or_retry(self):
        self.concurrent()
        self.stop_resets_pitch(correction_fault=lambda:setattr(self.f,"cancelled",True))
        with self.assertRaisesRegex(RuntimeError,"cancelled"):
            self.f.search()
        self.assertEqual(len(self.f.moves),1)
        self.assertIsNone(self.f.controller.last_search["sweep"])

    def test_correction_timeout_stays_inside_original_search_deadline(self):
        self.concurrent()
        self.stop_resets_pitch(travel=20.)
        with self.assertRaisesRegex(RuntimeError,"unavailable after stopping"):
            self.f.search(timeout=4.)
        self.assertLessEqual(self.f.now,104.)
        self.assertEqual(len(self.f.moves),1)
        self.assertFalse(self.f.controller.last_search["post_stop_correction"]["confirmed"])

    def test_pose_change_after_final_visual_check_cannot_fall_into_rebinding_sweep(self):
        from head_search import CurrentViewObserver
        self.concurrent()
        original = CurrentViewObserver._pose_matches
        matches = []
        def changed(probe, settled):
            matched = original(probe,settled)
            if "stop" in self.f.transport.calls and matched:
                matches.append(True)
                if len(matches) == 2:  # final check after poll's own check
                    self.f.pose["head_pitch"] = -4.21
            return matched
        with patch.object(CurrentViewObserver,"_pose_matches",changed):
            with self.assertRaisesRegex(RuntimeError,"Head pose changed after visual recheck"):
                self.f.search()
        self.assertEqual(self.f.moves,[])
        self.assertIsNone(self.f.controller.last_search["sweep"])
        self.assertFalse(self.f.controller.last_search["person_observed"])

    def test_fast_path_diagnostics_explain_skipped_quiet_view_without_images(self):
        self.concurrent()
        self.stop_resets_pitch()
        result = self.f.search()
        checks = result["visual_checks"]
        self.assertEqual(checks["quiet"]["reason"],"visual_frame_not_eligible")
        self.assertEqual(checks["quiet"]["frame"]["people"],[])
        self.assertEqual(checks["concurrent"]["reason"],"unique_person_observed")
        self.assertEqual(checks["post_stop"]["reason"],"unique_person_observed")
        self.assertIn("source_frame_sequence",checks["post_stop"]["frame"])
        self.assertNotIn("image",repr(checks))

    def test_old_unknown_unstable_or_nonunique_frames_do_not_take_fast_path(self):
        for fault in ("old_receipt", "old_capture", "same_sequence", "stale_pose", "moving_pose",
                      "wrong_pitch", "unconfirmed", "multiple", "missing_epoch", "wrong_frame_epoch"):
            with self.subTest(fault=fault):
                self.setUp()
                self.f.controller.head_move = None
                def vision():
                    result = self.vision()
                    frame = result["result"]
                    if fault == "old_receipt": frame["received_monotonic"] = 99.
                    if fault == "old_capture": frame["source_capture_mono"] = 99.
                    if fault == "same_sequence": frame["source_frame_sequence"] = 1
                    if fault == "unconfirmed": frame["tracks"][0]["track_state"] = "tentative"
                    if fault == "multiple": frame["tracks"] *= 2
                    if fault == "missing_epoch": frame["tracks"][0]["tracking_epoch"] = None
                    if fault == "wrong_frame_epoch": frame["tracking_epoch"] = "another-epoch"
                    return result
                self.f.controller.search_vision = vision
                if fault == "stale_pose": self.f.pose["ages"]["head"] = .8
                if fault == "wrong_pitch": self.f.pose["head_pitch"] = -3.
                if fault == "moving_pose":
                    def observe():
                        return {**self.f.pose,"head_yaw":(self.f.now-100)*20}
                    self.f.controller.observe = observe
                result = self.f.search()
                self.assertFalse(result["person_observed"])
                self.assertIsNone(result["visual_evidence"])
                self.assertEqual(self.f.transport.calls, ["start", "stop"])

    def test_changed_person_after_stop_is_rejected_without_sweep_or_restarting(self):
        self.concurrent(lambda result: result["result"]["tracks"][0].update(track_id="other"))
        with self.assertRaisesRegex(RuntimeError, "target changed"):
            self.f.search()
        self.assertFalse(self.f.controller.last_search["person_observed"])
        self.assertIsNone(self.f.controller.last_search["visual_evidence"])
        self.assertEqual(self.f.transport.calls, ["start", "stop"])
        self.assertEqual(self.f.moves, [])

    def test_post_stop_revalidation_requires_new_frames(self):
        self.concurrent(lambda result: result["result"].update(received_monotonic=101.2))
        with self.assertRaisesRegex(RuntimeError, "unavailable after stopping"):
            self.f.search()
        self.assertEqual(self.f.transport.calls, ["start", "stop"])
        self.assertEqual(self.f.moves, [])

    def test_stop_during_current_visual_probe_never_starts_vendor(self):
        vision = self.f.controller.search_vision
        def cancel():
            result = vision()
            if self.f.now > 100.5:
                self.f.cancelled = True
            return result
        self.f.controller.search_vision = cancel
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.f.search()
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_stop_during_post_stop_recheck_never_returns_a_visual_lock(self):
        self.concurrent(lambda _:setattr(self.f,"cancelled",True))
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.f.search()
        self.assertFalse(self.f.controller.last_search["person_observed"])
        self.assertEqual(self.f.transport.calls, ["start", "stop"])
        self.assertEqual(self.f.moves, [])

    def test_playback_resuming_before_current_view_return_prevents_shortcut(self):
        reads = []
        def playback():
            reads.append(self.f.now)
            # The final quiet-window poll is followed by a fresh check before
            # returning the visual candidate; playback starts between them.
            return len(reads)>1 and reads[-1] == reads[-2]
        self.f.controller.playback_reader = playback
        with self.assertRaisesRegex(RuntimeError,"Playback resumed"):
            self.f.search()
        self.assertEqual(self.f.transport.calls, [])
        self.assertEqual(self.f.moves, [])

    def test_playback_resuming_after_vendor_stop_rejects_visual_candidate(self):
        self.concurrent()
        self.f.controller.playback_reader = lambda:"stop" in self.f.transport.calls
        with self.assertRaisesRegex(RuntimeError,"Playback resumed"):
            self.f.search()
        self.assertFalse(self.f.controller.last_search["person_observed"])
        self.assertIsNone(self.f.controller.last_search["visual_evidence"])
        self.assertEqual(self.f.transport.calls, ["start", "stop"])
        self.assertEqual(self.f.moves, [])

    def test_borrowed_or_external_head_session_cannot_use_visual_shortcut(self):
        self.f.transport.data.update(active=True,owns_session=True,feedback=6,goal_id="policy-goal")
        result = self.f.search()
        self.assertFalse(result["person_observed"])
        self.assertTrue(result["borrowed_session"])
        self.assertFalse(result["stop_confirmed"])
        self.assertEqual(self.f.transport.calls, [])
        self.setUp()
        self.f.transport.data.update(active=True,owns_session=False,feedback=6,goal_id="external")
        with self.assertRaisesRegex(RuntimeError,"External HeadOnly"):
            self.f.search()
        self.assertEqual(self.f.transport.calls, [])

    def test_unconfirmed_native_stop_never_becomes_concurrent_visual_success(self):
        self.concurrent()
        self.f.transport.stop_tracking = lambda timeout:self.f.transport.calls.append("unconfirmed-stop")
        with self.assertRaisesRegex(RuntimeError,"stop did not release"):
            self.f.search()
        self.assertFalse(self.f.controller.last_search["completed"])
        self.assertFalse(self.f.controller.last_search["person_observed"])
        self.assertIsNone(self.f.controller.last_search["visual_evidence"])


class VisualCenteringTest(unittest.TestCase):
    def setUp(self):
        self.v = VisualFastPathTest()
        self.v.setUp()
        self.f = self.v.f
        self.target_yaw = -25.
        self.fault = None
        self.aim_calls = []
        original_vision = self.v.vision
        def vision():
            self.f.visible_yaw = self.f.pose["head_yaw"]
            result = original_vision()
            if self.f.moves:
                if self.fault in ("identity", "identity_consistent"):
                    result["result"]["tracks"][0]["track_id"] = "other"
                if self.fault == "epoch":
                    result["result"]["tracking_epoch"] = "new-epoch"
                    result["result"]["tracks"][0]["tracking_epoch"] = "new-epoch"
                if self.fault == "stale":
                    result["result"]["received_monotonic"] = 100.1
                if self.fault == "capture":
                    result["result"]["source_capture_mono"] = 100.1
            return result
        self.vision = self.v.vision = vision
        self.f.controller.search_vision = vision
        def move(**kwargs):
            self.f.move(**kwargs)
            self.f.pose["head_pitch"] = -28.2
            return {"submitted":True,"accepted":True,"submitted_mono":self.f.now,
                    "target_yaw_deg":kwargs["yaw"],"target_pitch_deg":kwargs["pitch"]}
        self.f.controller.head_move = move
        def aim(evidence):
            self.aim_calls.append((dict(evidence), dict(self.f.pose)))
            if self.fault == "calibration":
                return {"available":False,"reason":"horizontal_bearing_model_unverified"}
            bearing = self.target_yaw-evidence["head_yaw_deg"]
            historical_direction = (self.target_yaw+10 if self.fault == "identity"
                                    and self.f.moves else self.target_yaw)
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":max(-38., min(38., self.target_yaw)),
                    "unclamped_yaw_deg":historical_direction,"clamped":abs(self.target_yaw)>38,
                    "within_tolerance":abs(bearing)<=5, "tolerance_deg":5,
                    "profile_id":"camera", "profile_fingerprint":"changed" if self.f.moves
                        and self.fault == "profile" else "profile-a"}
        self.aim = aim
        self.f.controller.visual_aim = aim

    def test_current_visual_centering_uses_signed_target_and_confirms_new_frame(self):
        for initial, target, commanded in ((.6,-40.579,-38.),(-10.,25.,25.)):
            with self.subTest(target=target):
                self.setUp()
                self.f.pose["head_yaw"], self.target_yaw = initial, target
                result = self.f.search()
                self.assertEqual(result["evidence_source"],"calibrated_visual_centering")
                self.assertEqual([item[:2] for item in self.f.moves],[(commanded,25.)])
                self.assertEqual(self.f.transport.calls,[])
                center = result["visual_centering"]
                self.assertTrue(center["commanded"] and center["confirmed"])
                self.assertAlmostEqual(center["original_bearing_deg"],target-initial)
                self.assertAlmostEqual(center["final_bearing_deg"],target-commanded)
                self.assertEqual(center["final_evidence"],result["visual_evidence"])
                self.assertGreater(result["visual_evidence"]["head_settled_mono"],self.f.moves[0][2])
                self.assertGreater(result["visual_evidence"]["source_frame_sequence"],
                                   center["initial_evidence"]["source_frame_sequence"])

    def test_already_centered_preserves_observation_source_without_command(self):
        self.target_yaw = 3.
        result = self.f.search()
        self.assertEqual(result["evidence_source"],"current_view_visual")
        self.assertEqual(self.f.moves,[])
        self.assertFalse(result["visual_centering"]["commanded"])
        self.assertTrue(result["visual_centering"]["confirmed"])

    def test_slow_playback_ipc_cannot_expire_an_already_seen_current_person(self):
        original_aim = self.f.controller.visual_aim
        aim_ages = []
        def freshness_checked_aim(evidence):
            age = self.f.now-evidence["received_monotonic"]
            aim_ages.append(age)
            if age > .8:
                return {"available":False,"reason":"visual_aim_evidence_invalid"}
            return original_aim(evidence)
        def slow_playback():
            # Reproduce the live IPC cost that used to run between accepting a
            # frame and computing its calibrated aim.
            self.f.now += .5
            return False
        self.f.controller.visual_aim = freshness_checked_aim
        self.f.controller.playback_reader = slow_playback

        result = self.f.search()

        self.assertTrue(result["completed"] and result["person_observed"])
        self.assertTrue(result["visual_centering"]["confirmed"])
        self.assertTrue(aim_ages)
        self.assertLessEqual(max(aim_ages), .8)

    def test_slow_final_playback_ipc_cannot_expire_verified_centered_frame(self):
        def slow_only_after_final_aim():
            # The second aim call verifies the post-motion frame.  Model a
            # slower IPC immediately afterward without moving the head.
            if len(self.aim_calls) >= 2:
                self.f.now += 1.3
            return False
        self.f.controller.playback_reader = slow_only_after_final_aim

        result = self.f.search()

        self.assertTrue(result["completed"] and result["person_observed"])
        self.assertTrue(result["visual_centering"]["confirmed"])
        self.assertGreaterEqual(result["elapsed_ms"], 1300)

    def test_one_fresh_residual_correction_closes_the_visual_loop(self):
        def aim(evidence):
            # Model a calibrated visual residual after the first real pose is
            # reached.  The second command is derived from that new frame.
            target = -32. if self.f.moves else -25.
            bearing = target-evidence["head_yaw_deg"]
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":target, "unclamped_yaw_deg":target,
                    "clamped":False, "within_tolerance":abs(bearing)<=5,
                    "tolerance_deg":5, "direction_consistency_tolerance_deg":10,
                    "profile_id":"camera", "profile_fingerprint":"profile-a"}
        self.f.controller.visual_aim = aim

        result = self.f.search()

        self.assertTrue(result["completed"] and result["person_observed"])
        self.assertEqual([item[:2] for item in self.f.moves], [(-25.,25.),(-32.,25.)])
        center = result["visual_centering"]
        self.assertTrue(center["confirmed"])
        self.assertEqual(len(center["commands"]), 2)
        self.assertAlmostEqual(center["final_bearing_deg"], 0.)

    def test_mvp_primary_gate_accepts_live_5_216_degree_residual(self):
        def aim(evidence):
            target = -25. if not self.f.moves else -30.216
            bearing = target-evidence["head_yaw_deg"]
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":target, "unclamped_yaw_deg":target,
                    "clamped":False, "within_tolerance":abs(bearing)<=8,
                    "tolerance_deg":8, "retry_tolerance_deg":12,
                    "direction_consistency_tolerance_deg":15,
                    "profile_id":"camera", "profile_fingerprint":"profile-a"}
        self.f.controller.visual_aim = aim

        result = self.f.search()

        self.assertEqual([item[:2] for item in self.f.moves], [(-25.,25.)])
        center = result["visual_centering"]
        self.assertTrue(center["confirmed"])
        self.assertAlmostEqual(center["final_bearing_deg"], -5.216)
        self.assertEqual(center["acceptance_tier"], "primary")

    def test_nonconverging_eight_to_twelve_degree_residual_uses_retry_band(self):
        def aim(evidence):
            target = -9. if not self.f.moves else -18.
            bearing = target-evidence["head_yaw_deg"]
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":target, "unclamped_yaw_deg":target,
                    "clamped":False, "within_tolerance":abs(bearing)<=8,
                    "tolerance_deg":8, "retry_tolerance_deg":12,
                    "direction_consistency_tolerance_deg":15,
                    "profile_id":"camera", "profile_fingerprint":"profile-a"}
        self.f.controller.visual_aim = aim

        result = self.f.search()

        self.assertEqual([item[:2] for item in self.f.moves], [(-9.,25.)])
        center = result["visual_centering"]
        self.assertTrue(center["confirmed"])
        self.assertEqual(center["final_bearing_deg"], -9.)
        self.assertTrue(center["accepted_within_retry_band"])
        self.assertEqual(center["acceptance_tier"], "retry_band")

    def test_monotonically_decreasing_residual_gets_one_final_correction(self):
        targets = (-15., -25., -32., -32.)
        def aim(evidence):
            target = targets[min(len(self.f.moves), len(targets)-1)]
            bearing = target-evidence["head_yaw_deg"]
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":target, "unclamped_yaw_deg":target,
                    "clamped":False, "within_tolerance":abs(bearing)<=5,
                    "tolerance_deg":5, "direction_consistency_tolerance_deg":15,
                    "profile_id":"camera", "profile_fingerprint":"profile-a"}
        self.f.controller.visual_aim = aim

        result = self.f.search()

        self.assertTrue(result["completed"] and result["person_observed"])
        self.assertEqual([item[:2] for item in self.f.moves],
                         [(-15.,25.),(-25.,25.),(-32.,25.)])
        center = result["visual_centering"]
        self.assertEqual(len(center["commands"]), 3)
        self.assertEqual([item["absolute_bearing_deg"] for item in center["residuals"]],
                         [15.,10.,7.,0.])
        self.assertIn("centering_retry_2", result["visual_checks"])

    def test_non_decreasing_residual_stops_without_extra_correction(self):
        def aim(evidence):
            target = -15. if not self.f.moves else -30.
            bearing = target-evidence["head_yaw_deg"]
            return {"available":True, "reason":None, "track_id":evidence["track_id"],
                    "tracking_epoch":evidence["tracking_epoch"], "bearing_deg":bearing,
                    "target_yaw_deg":target, "unclamped_yaw_deg":target,
                    "clamped":False, "within_tolerance":abs(bearing)<=5,
                    "tolerance_deg":5, "direction_consistency_tolerance_deg":15,
                    "profile_id":"camera", "profile_fingerprint":"profile-a"}
        self.f.controller.visual_aim = aim

        with self.assertRaisesRegex(RuntimeError,"residual did not converge"):
            self.f.search()

        self.assertEqual([item[:2] for item in self.f.moves],[(-15.,25.)])
        center = self.f.controller.last_search["visual_centering"]
        self.assertFalse(center["confirmed"])
        self.assertEqual([item["absolute_bearing_deg"] for item in center["residuals"]],
                         [15.,15.])

    def test_native_stop_pitch_recovery_and_yaw_centering_share_one_command(self):
        self.v.concurrent()
        stop = self.f.transport.stop_tracking
        def reset(timeout):
            stop(timeout)
            self.f.pose["head_pitch"] = -4.21
        self.f.transport.stop_tracking = reset
        result = self.f.search()
        self.assertEqual(self.f.transport.calls,["start","stop"])
        self.assertEqual([item[:2] for item in self.f.moves],[(-25.,25.)])
        self.assertEqual(self.aim_calls[0][1]["head_pitch"],-28.2)
        self.assertEqual(result["head_after"]["pitch"],-28.2)
        self.assertTrue(result["post_stop_correction"]["confirmed"])
        self.assertTrue(result["visual_centering"]["confirmed"])

    def test_sweep_person_is_centered_before_search_returns(self):
        def after_sweep():
            result = self.vision()
            if not self.f.moves:
                result["result"]["tracks"] = []
            return result
        self.f.controller.search_vision = after_sweep
        result = self.f.search()
        self.assertEqual([item[:2] for item in self.f.moves],[(-38.,25.),(-25.,25.)])
        self.assertEqual(result["evidence_source"],"calibrated_visual_centering")
        self.assertEqual(result["sweep"]["visual_evidence"]["head_yaw_deg"],-38.)
        self.assertEqual(result["visual_evidence"]["head_yaw_deg"],-25.)
        self.assertLessEqual(self.f.now,115.)

    def test_vendor_feedback_five_requires_actual_visual_person(self):
        self.f.vendor_finds_person()
        self.f.people = 0
        result = self.f.search()
        self.assertEqual(result["feedback"],5)
        self.assertFalse(result["person_observed"])
        self.assertIsNone(result["visual_evidence"])
        self.assertEqual(self.aim_calls,[])
        self.assertLessEqual(self.f.now,115.)

    def test_borrowed_head_session_is_not_stopped_or_centered_even_with_feedback_five(self):
        self.f.transport.data.update(active=True,owns_session=True,feedback=5,goal_id="policy-goal")
        result = self.f.search()
        self.assertFalse(result["person_observed"])
        self.assertTrue(result["borrowed_session"])
        self.assertFalse(result["stop_confirmed"])
        self.assertEqual(self.f.moves,[])
        self.assertEqual(self.f.transport.calls,[])

    def test_missing_calibration_fails_without_head_command(self):
        self.fault = "calibration"
        with self.assertRaisesRegex(RuntimeError,"horizontal_bearing_model_unverified"):
            self.f.search()
        self.assertEqual(self.f.moves,[])
        self.assertFalse(self.f.controller.last_search["completed"])

    def test_changed_identity_profile_or_old_frame_never_retries_or_rebinds(self):
        for fault, error in (("identity","identity changed"),("epoch","identity changed"),
                             ("profile","calibration changed"),("stale","frame unavailable"),
                             ("capture","frame unavailable")):
            with self.subTest(fault=fault):
                self.setUp()
                self.fault = fault
                with self.assertRaisesRegex(RuntimeError,error):
                    self.f.search()
                self.assertEqual(len(self.f.moves),1)
                self.assertFalse(self.f.controller.last_search["visual_centering"]["confirmed"])
                self.assertIsNone(self.f.controller.last_search["sweep"])
                self.assertLessEqual(self.f.now,115.)

    def test_controlled_turn_can_reassociate_one_unique_track_by_base_direction(self):
        self.fault = "identity_consistent"
        result = self.f.search()
        transition = result["visual_centering"]["identity_transition"]
        self.assertEqual(transition["from_track_id"], "0")
        self.assertEqual(transition["to_track_id"], "other")
        self.assertEqual(transition["tracking_epoch"], "epoch")
        self.assertLessEqual(transition["direction_error_deg"], transition["tolerance_deg"])
        self.assertEqual(result["visual_evidence"]["track_id"], "other")

    def test_clamped_target_accepts_unique_person_at_verified_mechanical_limit(self):
        self.target_yaw = -55.
        result = self.f.search()
        self.assertEqual([item[:2] for item in self.f.moves],[(-38.,25.)])
        self.assertTrue(result["person_observed"])
        self.assertTrue(result["visual_centering"]["limited_by_head_range"])
        self.assertEqual(result["visual_centering"]["final_bearing_deg"], -17.)
        self.assertEqual(len(self.f.moves), 1)

    def test_stop_or_foreign_owner_before_publication_prevents_motion(self):
        for fault in ("stop","owner"):
            with self.subTest(fault=fault):
                self.setUp()
                def change(evidence):
                    result = self.aim(evidence)
                    if fault == "stop": self.f.cancelled = True
                    else: self.f.transport.data.update(active=True,owns_session=False)
                    return result
                self.f.controller.visual_aim = change
                with self.assertRaisesRegex(RuntimeError,"cancelled|ownership changed"):
                    self.f.search()
                self.assertEqual(self.f.moves,[])

    def test_stop_playback_or_unreached_pose_after_command_cannot_return_success(self):
        for fault, error in (("stop","cancelled"),("playback","Playback resumed"),
                             ("pose","frame unavailable")):
            with self.subTest(fault=fault):
                self.setUp()
                move = self.f.controller.head_move
                def change(**kwargs):
                    receipt = move(**kwargs)
                    if fault == "stop": self.f.cancelled = True
                    elif fault == "playback": self.f.controller.playback_reader = lambda:True
                    else: self.f.pose["head_pitch"] = -4.21
                    return receipt
                self.f.controller.head_move = change
                with self.assertRaisesRegex(RuntimeError,error):
                    self.f.search(timeout=3)
                self.assertEqual(len(self.f.moves),1)
                self.assertFalse(self.f.controller.last_search["person_observed"])
                self.assertLessEqual(self.f.now,103.)

    def test_missing_publication_receipt_cannot_claim_commanded_or_confirmed(self):
        move = self.f.controller.head_move
        def no_receipt(**kwargs):
            move(**kwargs)
        self.f.controller.head_move = no_receipt
        with self.assertRaisesRegex(RuntimeError,"publication unconfirmed"):
            self.f.search()
        center = self.f.controller.last_search["visual_centering"]
        self.assertTrue(center["attempted"])
        self.assertFalse(center["commanded"] or center["confirmed"])

    def test_delayed_servo_travel_waits_for_actual_target_and_new_stable_frame(self):
        move = self.f.controller.head_move
        pending = {}
        def delayed(**kwargs):
            prior = self.f.pose["head_yaw"]
            receipt = move(**kwargs)
            pending.update(yaw=kwargs["yaw"],at=self.f.now+.7)
            self.f.pose["head_yaw"] = prior
            return receipt
        def observe():
            if pending and self.f.now >= pending["at"]:
                self.f.pose["head_yaw"] = pending["yaw"]
            return self.f.pose
        self.f.controller.head_move, self.f.controller.observe = delayed, observe
        result = self.f.search()
        self.assertTrue(result["visual_centering"]["confirmed"])
        self.assertEqual(len(self.f.moves),1)
        self.assertGreaterEqual(result["visual_evidence"]["head_settled_mono"],
                                self.f.moves[0][2]+.7+.25)


if __name__ == "__main__":
    unittest.main()
