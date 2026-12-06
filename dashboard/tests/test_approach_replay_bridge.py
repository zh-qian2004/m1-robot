"""Cross-module checks: real routes/fusion/controller with simulated hardware."""
import unittest

from approach_replay_bridge import ReplayBridge


class ApproachReplayBridgeTest(unittest.TestCase):
    def run_scenario(self, scenario, *, current_view=False, **kwargs):
        kwargs.setdefault("perception_mode", "post_vendor_head_aim_prelock")
        bridge = ReplayBridge(scenario=scenario, **kwargs)
        self.addCleanup(bridge.close)
        utterance = {
            "session_id": "integration-session", "turn_id": "integration-turn",
            "start_captured_mono": 99., "end_captured_mono": 100.,
            "discontinuity": False, "timing_source": "ros_arrival_rechunked",
            "audio_rechunk_uncertainty_ms": 20.,
        }
        if current_view:
            utterance = {"session_id": "integration-session", "turn_id": "integration-turn",
                         "selection_mode": "current_view"}
            bridge.head_pitch_override = 20.8
        status, result = bridge.request("POST", "/api/approach/start", {
            "utterance": utterance, "client_request_id": "integration-call",
            "reason": "offline replay, simulated hardware",
        })
        self.assertEqual(status, 202, result)
        self.assertFalse(result["started"])
        for _ in range(160):
            status, result = bridge.request("GET", "/api/approach/status")
            self.assertEqual(status, 200, result)
            if not result.get("active"):
                break
        self.assertFalse(result.get("active"), result)
        return bridge, result

    def test_current_view_with_raised_head_approaches_and_reports_wheel_motion(self):
        _, result = self.run_scenario("arrival", current_view=True, bearing_deg=30.)
        self.assertEqual(result["state"], "arrived", result)
        self.assertEqual(result["head_search"], {})
        self.assertTrue(result["native_start_accepted"])
        self.assertTrue(result["started"])
        self.assertTrue(result["physical_stop_confirmed"])

    def test_shipped_caller_route_uses_native_target_and_native_arrival(self):
        for bearing in (-30., 0., 30.):
            with self.subTest(bearing=bearing):
                bridge, result = self.run_scenario("arrival", current_view=True,
                                                   perception_mode=None, bearing_deg=bearing)
                self.assertEqual(result["perception_mode"], "vendor_polar")
                self.assertEqual(result["state"], "arrived", result)
                self.assertEqual(result["target"]["source"], "/audio_track/polar_target")
                self.assertEqual(result["native_feedback"], 11)
                self.assertTrue(result["physical_stop_confirmed"])

    def test_positive_software_chain_uses_real_fusion_and_confirms_both_stops(self):
        for bearing in (25., 0., -25.):
            with self.subTest(bearing=bearing):
                bridge, result = self.run_scenario("arrival", bearing_deg=bearing)
                self.assertEqual(result["state"], "arrived", result)
                self.assertTrue(result["completion_confirmed"])
                self.assertTrue(result["physical_stop_confirmed"])
                self.assertTrue(result["native_stop_confirmed"])
                self.assertAlmostEqual(result["stop_distance_m"], .5)
                self.assertGreaterEqual(result["target"]["distance_m"], .45)
                self.assertLessEqual(result["target"]["distance_m"], .55)
                self.assertAlmostEqual(result["target"]["bearing_deg"], bearing, delta=.5)
                self.assertTrue(result["native_target_evidence"]["verified"])
                self.assertTrue(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))
                self.assertTrue(any(x["action"] == "MOTION_STOP" for x in bridge.motion.calls))
                report = bridge.report()
                self.assertTrue(report["hardware_simulated"])
                self.assertFalse(report["physical_success_evidence"])

    def test_head_not_found_does_not_start_fullplan(self):
        bridge, result = self.run_scenario("head_not_found")
        self.assertEqual(result["state"], "blocked", result)
        self.assertEqual(result["reason"], "vendor_head_direction_unavailable")
        self.assertFalse(result["head_search"]["person_observed"])
        self.assertEqual(result["head_search"]["feedback"], 6)
        self.assertTrue(result["call_event_id"].startswith("call-"))
        self.assertFalse(result["completion_confirmed"])
        self.assertFalse(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_local_sweep_preserves_vendor_failure_and_locks_real_fused_target(self):
        for bearing in (-38., 0., 38.):
            with self.subTest(bearing=bearing):
                bridge, result = self.run_scenario("bounded_sweep", bearing_deg=bearing)
                self.assertEqual(result["state"], "arrived", result)
                self.assertEqual(result["head_search"]["feedback"], 6)
                self.assertEqual(result["head_search"]["evidence_source"], "bounded_head_sweep")
                self.assertTrue(result["native_target_evidence"]["verified"])

    def test_local_sweep_cannot_rebind_to_another_visual_identity(self):
        bridge, result = self.run_scenario("bounded_sweep_target_changed")
        self.assertEqual(result["state"], "blocked", result)
        self.assertEqual(result["reason"], "head_search_target_changed")
        self.assertFalse(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_visual_fast_paths_run_real_search_fusion_and_arrival(self):
        for source in ("current_view_visual", "vendor_concurrent_visual"):
            for bearing in (-38., 0., 38.):
                with self.subTest(source=source, bearing=bearing):
                    bridge, result = self.run_scenario(source, bearing_deg=bearing)
                    self.assertEqual(result["state"], "arrived", result)
                    self.assertTrue(result["completion_confirmed"])
                    self.assertTrue(result["physical_stop_confirmed"])
                    self.assertTrue(result["native_stop_confirmed"])
                    self.assertAlmostEqual(result["stop_distance_m"], .5)
                    self.assertAlmostEqual(result["target"]["distance_m"], .5, delta=.05)
                    self.assertAlmostEqual(result["target"]["bearing_deg"], bearing, delta=.5)
                    self.assertTrue(result["native_target_evidence"]["verified"])
                    report = bridge.report()
                    replay = report["search_replays"][0]
                    search = replay["result"]  # API projects a smaller diagnostic summary.
                    self.assertEqual(search["evidence_source"], source)
                    self.assertEqual(result["head_search"]["evidence_source"], source)
                    for field in ("visual_evidence", "vendor_started", "timings", "post_stop_correction", "visual_checks"):
                        self.assertEqual(result["head_search"].get(field), search.get(field))
                    self.assertEqual(search["visual_evidence"]["track_id"], 7)
                    self.assertEqual(search["visual_evidence"]["tracking_epoch"], "simulated-camera-epoch")
                    self.assertNotEqual(search["feedback"], 5)
                    self.assertTrue(search["stop_confirmed"])
                    calls = [row["action"] for row in bridge.head.calls]
                    self.assertNotIn("head_move", calls)
                    self.assertTrue(report["hardware_simulated"])
                    self.assertFalse(report["physical_success_evidence"])
                    if source == "current_view_visual":
                        self.assertNotIn("HeadOnly.start", calls)
                        self.assertNotIn("HeadOnly.stop", calls)
                        self.assertLess(replay["simulated_duration_ms"], 2000)
                    else:
                        self.assertEqual(calls.count("HeadOnly.start"), 1)
                        self.assertEqual(calls.count("HeadOnly.stop"), 1)
                        goals = [row["goal_id"] for row in bridge.head.calls if "goal_id" in row]
                        self.assertEqual(goals, ["simulated-headonly-goal"]*2)
                        self.assertLess(replay["simulated_duration_ms"], 6000)
                    self.assertTrue(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_visual_fast_paths_cannot_rebind_to_another_person(self):
        for source in ("current_view_visual", "vendor_concurrent_visual"):
            with self.subTest(source=source):
                bridge, result = self.run_scenario(source+"_target_changed")
                self.assertEqual(result["state"], "blocked", result)
                self.assertEqual(result["reason"], "head_search_target_changed")
                self.assertEqual(result["head_search"]["evidence_source"], source)
                self.assertFalse(result["started"])
                self.assertFalse(result["completion_confirmed"])
                self.assertFalse(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_native_stop_pitch_reset_is_corrected_before_same_person_arrival(self):
        for bearing in (-35., 0., 35.):
            with self.subTest(bearing=bearing):
                bridge, result = self.run_scenario("vendor_concurrent_visual_stop_reset", bearing_deg=bearing)
                self.assertEqual(result["state"], "arrived", result)
                self.assertTrue(result["completion_confirmed"] and result["native_target_evidence"]["verified"])
                self.assertAlmostEqual(result["target"]["distance_m"], .5, delta=.05)
                replay = bridge.report()["search_replays"][0]
                search = replay["result"]
                correction = search["post_stop_correction"]
                self.assertEqual(search["evidence_source"], "calibrated_visual_centering")
                self.assertTrue(search["visual_centering"]["commanded"])
                self.assertTrue(search["visual_centering"]["confirmed"])
                self.assertEqual(search["feedback"], 6)
                self.assertTrue(correction["attempted"] and correction["confirmed"])
                self.assertEqual(correction["head_before"]["pitch"], -4.21)
                self.assertEqual(correction["target_pitch_deg"], 25.)
                self.assertAlmostEqual(correction["head_after"]["pitch"], -28.2)
                self.assertGreaterEqual(correction["elapsed_ms"], 600)
                self.assertLess(replay["simulated_duration_ms"], 15000)
                self.assertEqual(search["visual_evidence"]["track_id"], 7)
                for field in ("post_stop_correction", "visual_checks"):
                    self.assertEqual(result["head_search"].get(field), search.get(field))
                actions = [row["action"] for row in bridge.head.calls]
                self.assertEqual(actions[:3], ["HeadOnly.start", "HeadOnly.stop", "head_move"])
                self.assertEqual(actions.count("head_move"), 1)

    def test_target_change_after_pitch_correction_blocks_fullplan(self):
        bridge, result = self.run_scenario("vendor_concurrent_visual_stop_reset_target_changed")
        self.assertEqual(result["state"], "blocked", result)
        self.assertEqual(result["reason"], "head_search_target_changed")
        self.assertTrue(result["head_search"]["post_stop_correction"]["confirmed"])
        self.assertFalse(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_target_change_during_pitch_recovery_is_rejected_before_prelock(self):
        bridge = ReplayBridge(scenario="vendor_concurrent_visual_stop_reset")
        self.addCleanup(bridge.close)
        bridge.change_target_during_recovery = True
        status, result = bridge.request("POST", "/api/approach/start", {
            "utterance": {"session_id":"integration", "turn_id":"reset-changed",
                "start_captured_mono":99., "end_captured_mono":100.,
                "discontinuity":False, "timing_source":"ros_arrival_rechunked",
                "audio_rechunk_uncertainty_ms":20.}})
        self.assertEqual(status, 409, result)
        self.assertIn("Visual centering target identity changed", result["error"]["message"])
        self.assertFalse(bridge.head.controller.last_search["completed"])
        self.assertEqual([row["action"] for row in bridge.head.calls],
                         ["HeadOnly.start", "HeadOnly.stop", "head_move"])
        self.assertEqual(bridge.session.calls, [])

    def test_prelock_does_not_reuse_old_matching_frame_after_latest_person_changes(self):
        bridge = ReplayBridge(scenario="bounded_sweep")
        self.addCleanup(bridge.close)
        search = bridge.head.search_once(timeout=15)
        bridge.frames(4)  # Valid post-search geometry exists in history.
        bridge.replace_search_target = True
        bridge.frames(1)
        result = bridge.perception.prelock_call({
            "session_id":"integration", "turn_id":"changed-after-search",
            "start_captured_mono":99., "end_captured_mono":100.,
            "discontinuity":False, "timing_source":"ros_arrival_rechunked",
            "audio_rechunk_uncertainty_ms":20.}, vendor_head_search=search)
        self.assertEqual(result["reason"], "head_search_target_changed", result)
        self.assertFalse(result["motion_ready"])

    def test_target_loss_after_start_stops_without_claiming_arrival(self):
        bridge, result = self.run_scenario("target_lost")
        self.assertEqual(result["state"], "failed", result)
        self.assertTrue(result["native_start_accepted"])
        self.assertFalse(result["started"])
        self.assertFalse(result["completion_confirmed"])
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertTrue(result["native_stop_confirmed"])
        self.assertTrue(any(x["action"] == "MOTION_STOP" for x in bridge.motion.calls))

    def test_latest_head_feedback_can_cover_previous_frame_receipt_uncertainty(self):
        # All three receipt timestamps equal the poll timestamp. The next
        # already-received head sample must cover the previous frame's +80ms
        # uncertainty, without fabricating future feedback or changing clocks.
        bridge, result = self.run_scenario("zero_latency_receipts")
        self.assertEqual(result["state"], "arrived", result)
        self.assertTrue(result["completion_confirmed"])
        self.assertTrue(any(x["action"] == "FullPlan.start" for x in bridge.session.calls))

    def test_delayed_head_window_selection_never_masks_latest_target_loss(self):
        bridge, result = self.run_scenario("zero_latency_target_lost")
        self.assertEqual(result["state"], "failed", result)
        self.assertTrue(result["native_start_accepted"])
        self.assertFalse(result["started"])
        self.assertFalse(result["completion_confirmed"])
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertTrue(result["native_stop_confirmed"])
        # Once loss is present, no subsequent frame may continue approaching.
        started = next(i for i, row in enumerate(bridge.trace) if row["state"] == "approaching")
        self.assertEqual(bridge.trace[started+1]["state"], "stopping")

    def test_unrelated_routes_cannot_reach_real_services(self):
        bridge = ReplayBridge()
        self.addCleanup(bridge.close)
        status, result = bridge.request("POST", "/api/audio/speak", {"text": "must never play"})
        self.assertEqual(status, 403)

    def test_deferred_head_coverage_does_not_hide_new_native_target_mismatch(self):
        bridge = ReplayBridge(scenario="zero_latency_receipts", perception_mode="post_vendor_head_aim_prelock")
        self.addCleanup(bridge.close)
        status, result = bridge.request("POST", "/api/approach/start", {
            "utterance": {"session_id": "integration", "turn_id": "native-mismatch",
                "start_captured_mono": 99., "end_captured_mono": 100.,
                "discontinuity": False, "timing_source": "ros_arrival_rechunked",
                "audio_rechunk_uncertainty_ms": 20.}})
        self.assertEqual(status, 202)
        for _ in range(20):
            _, result = bridge.request("GET", "/api/approach/status")
            if result["native_start_accepted"]:
                break
        self.assertEqual(result["state"], "approaching", result)
        original = bridge.sources.frame
        def mismatched_frame():
            original()
            bridge.sources.native["raw"]["angle"] += 60
        bridge.sources.frame = mismatched_frame
        _, result = bridge.request("GET", "/api/approach/status")
        self.assertEqual(result["state"], "stopping", result)
        self.assertFalse(result["completion_confirmed"])


if __name__ == "__main__":
    unittest.main()
