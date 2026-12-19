import copy
import unittest
from unittest import mock

from m1_approach_person_fixtures import ApproachControllerTestBase, Clock, DevelopmentPerception, Motion, PreparedSession, Ros, Session
from approach_perception import ApproachPerception
from approach_person import ApproachController


class ExperimentalApproachControllerTest(ApproachControllerTestBase):
    def fixed_navigation(self):
        polar = {"valid": True, "distance_m": 1., "age_ms": 0., "azimuth_deg": 0., "received_mono": 100.}
        self.vendor_motion(polar)
        self.controller.perception = ApproachPerception(None, None, None, lambda: {}, clock=self.clock)
        self.controller.perception.config["development_native_target"] = {
            "enabled": True, "evidence_id": "test-polar", "angle_unit": "degrees", "angle_sign": 1,
            "angle_offset_deg": 0., "angle_reference": "head", "head_yaw_zero_deg": .3,
            "max_time_skew_ms": 300,
        }
        self.ros.sensors["pose"] = {"frame_id": "map", "position": [2., 3., 0.],
            "quaternion": [0., 0., 0., 1.], "received_mono": 100., "timestamp_valid": True, "age_ms": 0., "sequence": 1}
        self.ros.head_sample = mock.Mock(return_value={"yaw_deg": .3, "received_mono": 100.})
        self.ros.status = lambda: {"ready": True, "blocking_reasons": []}
        self.session.follow_identity = mock.Mock(side_effect=lambda: (7, self.clock.value))
        self.ros.navigate = mock.Mock(return_value={"id": "vendor-goal", "accepted": True})
        nav = {"id": "vendor-goal", "state": "executing"}
        self.ros.navigation_snapshot = mock.Mock(return_value=nav)
        self.ros.cancel = mock.Mock(return_value={"requested": True})
        return polar, nav

    def test_fixed_goal_uses_one_frozen_point_and_confirms_physical_stop(self):
        polar, nav = self.fixed_navigation()
        op = self.start(fixed_goal=True)
        self.controller.tick()
        run = self.controller.snapshot()
        self.assertEqual(run["state"], "approaching", run)
        goal = {"frame_id": "map", "x": 2.7, "y": 3., "yaw": 0.}
        self.ros.navigate.assert_called_once_with(goal, timeout=2, owner_id=op["operation_id"])
        self.ros.head_sample.assert_called_once_with(at_or_before=100.)
        self.assertEqual(run["fixed_person"]["x"], 3.)
        self.assertFalse(self.session.calls)
        polar.update(distance_m=1.8, azimuth_deg=-30.)
        self.assertEqual(self.step()["fixed_goal"], goal)
        self.ros.navigate.assert_called_once()
        self.ros.head_sample.assert_called_once()
        self.ros.sensors["pose"].update(position=[2.7, 3., 0.], sequence=2)
        nav["state"] = "succeeded"
        self.session.follow_identity.side_effect = lambda: (None, self.clock.value)
        self.assertEqual(self.step()["state"], "stopping")
        self.confirm_stop()
        result = self.step(.6)
        self.assertEqual(result["state"], "arrived", result)
        self.assertAlmostEqual(result["fixed_goal_stop_distance_m"], .3)
        self.assertTrue(result["physical_stop_confirmed"])

    def test_fixed_goal_stops_on_identity_loss_without_starting_fullplan(self):
        _, nav = self.fixed_navigation()
        op = self.start(fixed_goal=True)
        self.controller.tick()
        self.session.follow_identity.side_effect = lambda: (None, self.clock.value)
        self.assertEqual(self.step()["reason"], "fixed_goal_target_lost")
        self.ros.cancel.assert_called_once_with(owner_id=op["operation_id"])
        self.ros.navigate.assert_called_once()
        self.assertFalse(self.session.calls)
        self.assertEqual(self.motion.calls[0][0], "stop")
        nav["state"] = "canceled"
        self.confirm_stop()
        self.assertEqual(self.step(.6)["state"], "failed")

    def test_fixed_goal_blocks_before_target_acquisition_when_navigation_has_no_map(self):
        self.fixed_navigation()
        self.ros.status = lambda: {"ready": False, "blocking_reasons": ["map_pose_unavailable"]}
        result = self.start(fixed_goal=True)
        self.assertEqual(result["reason"], "fixed_goal_navigation_unavailable")
        self.assertEqual(result["blocking_reasons"], ["map_pose_unavailable"])
        self.ros.navigate.assert_not_called()
        self.assertFalse(self.session.calls)

    def test_fullplan_probe_starts_action_then_requires_native_target_within_grace(self):
        self.perception=DevelopmentPerception(self.clock)
        self.perception.native_lock=False
        self.perception.probe_start=True
        self.controller=ApproachController(self.perception,self.session,self.ros,self.motion,
            config={"development_motion":{
                "enabled":True,"allow_fullplan_target_acquisition_probe":True,
                "target_acquisition_grace_seconds":2.}},
            clock=self.clock,auto_run=False)

        started=self.start()
        self.assertEqual(started["state"],"acquiring")
        self.controller.tick()
        running=self.controller.snapshot()
        self.assertEqual(running["state"],"approaching",running)
        self.assertTrue(running["native_start_accepted"], running)
        self.assertFalse(running["started"])
        self.assertTrue(running["fullplan_probe_start"],running)
        self.assertEqual(self.session.calls,[('start',2)])

        self.assertEqual(self.step(.5)["state"],"approaching")
        expired=self.step(2.)
        self.assertEqual(expired["state"],"stopping",expired)
        self.assertEqual(expired["reason"],"native_target_unavailable")

    def test_development_probe_can_remain_runtime_lock_after_vendor_grace(self):
        self.perception = DevelopmentPerception(self.clock)
        self.perception.native_lock = False
        self.perception.probe_start = True
        self.controller = ApproachController(
            self.perception, self.session, self.ros, self.motion,
            config={"development_motion": {
                "enabled": True,
                "allow_fullplan_target_acquisition_probe": True,
                "allow_visual_lidar_runtime_lock": True,
                "target_acquisition_grace_seconds": .5,
            }}, clock=self.clock, auto_run=False)

        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "approaching")
        result = self.step(.75)

        self.assertEqual(result["state"], "approaching", result)
        self.assertTrue(result["native_start_accepted"])
        self.assertEqual(self.session.calls, [("start", 2)])

    def test_front_hemisphere_development_mode_starts_fullplan_only_after_native_prelock(self):
        perception=DevelopmentPerception(self.clock)
        controller=ApproachController(perception,self.session,self.ros,self.motion,config={
            "development_motion":{
                "enabled":True,"scope":"single_static_caller_front_hemisphere",
                "perception_mode":"post_vendor_head_aim_prelock","backend":"vendor_fullplan"},
            "verified_max_speed_m_s":.3,
            "motion_profile_evidence":{
                "verified":False,"source":"vendor/planner_params.yaml",
                "profile":"native-wheel-FullPlan"}},clock=self.clock,auto_run=False)
        search={"completed":True,"person_observed":True,"stop_confirmed":True,"feedback":5}
        accepted=controller.start(
            {"turn_id":"turn-v2","session_id":"voice-v2"},
            vendor_head_search=search)
        self.assertTrue(accepted["accepted"],accepted)
        self.assertEqual(accepted["execution_scope"],"single_static_caller_front_hemisphere")
        self.assertEqual(accepted["travel_limit_method"],"vendor_config_time_upper_bound")
        self.assertFalse(accepted["travel_limit_fallback_verified"])
        self.assertTrue(accepted["travel_limit_fallback_available"])
        controller.tick()
        running=controller.snapshot()
        self.assertEqual(running["state"],"approaching",running)
        self.assertTrue(running["native_start_accepted"])
        self.assertEqual(running["backend"],"vendor_fullplan")
        self.assertEqual(perception.calls[0][0],"prelock")
        self.assertEqual(perception.calls[0][2],search)
        self.assertEqual(self.session.calls,[('start',2)])
        self.clock.value += .1
        self.ros.sensors["vehicle"]["sequence"] += 1
        self.ros.sensors["odometry"]["sequence"] += 1
        controller.tick()
        self.assertEqual(perception.calls[-1][0],"track-development")
        self.assertTrue(perception.calls[-1][2])

    def test_development_prelock_retries_brief_stale_sensor_results_before_fullplan(self):
        for stale_reason in ("lidar_stale", "vision_stale", "fullplan_probe_observation_stale"):
            with self.subTest(reason=stale_reason):
                self.setUp()
                perception = DevelopmentPerception(self.clock)
                original = perception.prelock_call
                attempts = 0

                def prelock(utterance, *, vendor_head_search=None):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        perception.calls.append(("prelock", utterance, copy.deepcopy(vendor_head_search)))
                        return {"available": False, "reason": stale_reason}
                    return original(utterance, vendor_head_search=vendor_head_search)

                perception.prelock_call = prelock
                controller = ApproachController(perception, self.session, self.ros, self.motion, config={
                    "development_motion": {"enabled": True, "backend": "vendor_fullplan"},
                    "verified_max_speed_m_s": .3,
                    "motion_profile_evidence": {"verified": False, "source": "vendor/planner_params.yaml",
                                                "profile": "native-wheel-FullPlan"},
                    "acquisition_retry_seconds": 8,
                }, clock=self.clock, auto_run=False)
                controller.start({"turn_id": "turn-v2", "session_id": "voice-v2"})
                controller.tick()
                retrying = controller.snapshot()
                self.assertEqual(retrying["state"], "acquiring", retrying)
                self.assertEqual(retrying["acquire_retries"], 1)
                self.assertEqual(retrying["last_acquire_retry_reason"], stale_reason)
                self.assertEqual(self.session.calls, [])
                self.clock.value += .2
                controller.tick()
                running = controller.snapshot()
                self.assertEqual(running["state"], "approaching", running)
                self.assertTrue(running["native_start_accepted"])
                self.assertEqual(self.session.calls, [("start", 2)])

    def test_development_prelock_retries_transient_sensor_pairing_gap(self):
        for transient_reason in ("sensor_time_mismatch", "range_history_unavailable", "head_pose_stale"):
            with self.subTest(reason=transient_reason):
                clock = Clock()
                ros, session, motion = Ros(clock), Session(), Motion()
                perception = DevelopmentPerception(clock)
                original = perception.prelock_call
                attempts = 0
                def prelock(utterance, *, vendor_head_search=None):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        return {"available": False, "reason": transient_reason}
                    return original(utterance, vendor_head_search=vendor_head_search)
                perception.prelock_call = prelock
                controller = ApproachController(perception, session, ros, motion, config={
                    "development_motion": {"enabled": True, "backend": "vendor_fullplan"},
                    "verified_max_speed_m_s": .3,
                    "motion_profile_evidence": {"verified": False, "source": "vendor/planner_params.yaml",
                                                "profile": "native-wheel-FullPlan"},
                    "acquisition_retry_seconds": 8,
                }, clock=clock, auto_run=False)
                controller.start({"turn_id": "turn-v2", "session_id": "voice-v2"})
                controller.tick()
                self.assertEqual(controller.snapshot()["state"], "acquiring")
                clock.value += .2
                controller.tick()
                self.assertEqual(controller.snapshot()["state"], "approaching")

    def test_development_prelock_waits_for_vendor_polar_startup(self):
        perception = DevelopmentPerception(self.clock)
        original = perception.prelock_call
        attempts = 0

        def prelock(utterance, *, vendor_head_search=None):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                result = original(utterance, vendor_head_search=vendor_head_search)
                result["native_target_lock_verified"] = False
                result["native_target_evidence"] = {
                    "verified": False, "reason": "native_target_unavailable"}
                return result
            return original(utterance, vendor_head_search=vendor_head_search)

        perception.prelock_call = prelock
        controller = ApproachController(perception, self.session, self.ros, self.motion, config={
            "development_motion": {"enabled": True, "backend": "vendor_fullplan"},
            "verified_max_speed_m_s": .3,
            "motion_profile_evidence": {"verified": False, "source": "vendor/planner_params.yaml",
                                        "profile": "native-wheel-FullPlan"},
            "acquisition_retry_seconds": 8,
        }, clock=self.clock, auto_run=False)
        controller.start({"turn_id": "turn-v2", "session_id": "voice-v2"})
        for expected_attempt in (1, 2):
            controller.tick()
            retrying = controller.snapshot()
            self.assertEqual(retrying["state"], "acquiring", retrying)
            self.assertEqual(retrying["acquire_retries"], expected_attempt)
            self.assertEqual(retrying["last_acquire_retry_reason"], "native_target_unavailable")
            self.assertEqual(self.session.calls, [])
            self.clock.value += .2
        controller.tick()
        running = controller.snapshot()
        self.assertEqual(running["state"], "approaching", running)
        self.assertTrue(running["native_start_accepted"])
        self.assertEqual(self.session.calls, [("start", 2)])

    def test_development_prelock_does_not_retry_native_geometry_conflict(self):
        perception = DevelopmentPerception(self.clock)
        original = perception.prelock_call

        def prelock(utterance, *, vendor_head_search=None):
            result = original(utterance, vendor_head_search=vendor_head_search)
            result["native_target_lock_verified"] = False
            result["native_target_evidence"] = {
                "verified": False, "reason": "native_target_geometric_mismatch"}
            return result

        perception.prelock_call = prelock
        controller = ApproachController(perception, self.session, self.ros, self.motion, config={
            "development_motion": {"enabled": True, "backend": "vendor_fullplan"},
            "verified_max_speed_m_s": .3,
            "motion_profile_evidence": {"verified": False, "source": "vendor/planner_params.yaml",
                                        "profile": "native-wheel-FullPlan"},
            "acquisition_retry_seconds": 8,
        }, clock=self.clock, auto_run=False)
        controller.start({"turn_id": "turn-v2", "session_id": "voice-v2"})
        controller.tick()
        blocked = controller.snapshot()
        self.assertEqual(blocked["state"], "blocked", blocked)
        self.assertEqual(blocked["reason"], "native_target_geometric_mismatch")
        self.assertEqual(blocked["acquire_retries"], 0)
        self.assertEqual(self.session.calls, [])

    def test_development_prelock_blocks_if_lidar_stays_stale_past_retry_deadline(self):
        perception = DevelopmentPerception(self.clock)
        perception.prelock_call = lambda utterance, *, vendor_head_search=None: {
            "available": False, "reason": "lidar_stale"}
        controller = ApproachController(perception, self.session, self.ros, self.motion, config={
            "development_motion": {"enabled": True, "backend": "vendor_fullplan"},
            "verified_max_speed_m_s": .3,
            "motion_profile_evidence": {"verified": False, "source": "vendor/planner_params.yaml",
                                        "profile": "native-wheel-FullPlan"},
            "acquisition_retry_seconds": 1,
        }, clock=self.clock, auto_run=False)
        controller.start({"turn_id": "turn-v2", "session_id": "voice-v2"})
        controller.tick()
        self.assertEqual(controller.snapshot()["state"], "acquiring")
        self.clock.value += 1.1
        controller.tick()
        blocked = controller.snapshot()
        self.assertEqual(blocked["state"], "blocked", blocked)
        self.assertEqual(blocked["reason"], "lidar_stale")
        self.assertEqual(self.session.calls, [])

    def test_preparation_is_skipped_for_known_missing_calibration(self):
        self.controller.session = self.session = PreparedSession()
        self.perception.status = lambda: {"motion_authorized": True,
            "missing_calibration": ["camera_lidar_transform_unverified"]}
        self.perception.native_lock = False
        result = self.start()
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result["accepted"])
        self.assertFalse(result["started"])
        self.assertEqual(result["blocking_reasons"], ["camera_lidar_transform_unverified"])
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "blocked")
        self.assertEqual(self.session.calls, [])


if __name__ == "__main__":
    unittest.main()
