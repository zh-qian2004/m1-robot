import copy
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_perception import ApproachPerception
from approach_person import ApproachController, ApproachError


class Clock:
    def __init__(self):
        self.value = 100.

    def __call__(self):
        return self.value


class Ros:
    def __init__(self, clock):
        self.clock, self.confirmed, self.calls = clock, False, []
        self.snapshot_options = []
        self.sensors = {
            "business": {"received_age_ms": 0, "is_on_car": 1, "is_on_charger": 0, "is_charging": 0},
            "scan": {"timestamp_valid": True, "age_ms": 0, "valid_count": 100},
            "vehicle": {"received_age_ms": 0, "sequence": 10, "left_speed_raw": 0, "right_speed_raw": 0,
                        "left_fault": 0, "right_fault": 0},
            "odometry": {"timestamp_valid": True, "age_ms": 0, "sequence": 1, "frame_id": "odom_combined", "position": [0, 0, 0]},
        }

    def sensor_snapshot(self, **kwargs):
        self.snapshot_options.append(kwargs)
        return copy.deepcopy(self.sensors)

    def status(self):
        return {"ros_online": True, "ready": False, "blocking_reasons": ["map_unavailable", "map_pose_unavailable"]}

    def motion_ros_online(self):
        return True

    def fresh_stopped(self, sequence, *, since_mono):
        self.calls.append((sequence, since_mono))
        confirmed = self.confirmed and self.sensors["vehicle"]["sequence"] > sequence and self.clock() - since_mono >= .5
        return {"confirmed": confirmed, "stopped": confirmed, "vehicle_sequence": self.sensors["vehicle"]["sequence"]}


class Session:
    def __init__(self):
        self.id, self.accepted, self.active = None, False, False
        self.feedback, self.confirmed, self.pending, self.error = None, False, False, None
        self.acceptance_outstanding, self.cleanup_pending = False, False
        self.calls = []
        self.start_hook = None

    def snapshot(self):
        return {"session_id": self.id, "start_accepted": self.accepted, "active": self.active,
                "pending_start": self.pending, "feedback_code": self.feedback, "stop_confirmed": self.confirmed,
                "execution_state": "executing" if self.active else "stopped" if self.confirmed else "idle",
                "last_error": self.error, "supports_target_id": False, "supports_target_roi": False,
                "acceptance_outstanding": self.acceptance_outstanding, "cleanup_pending": self.cleanup_pending,
                "target_lock_verified": False}

    def start_interaction(self, timeout):
        self.calls.append(("start", timeout))
        if self.start_hook:
            self.start_hook()
        self.id, self.accepted, self.active = "owned-native-session", True, True
        return self.snapshot()

    def stop_interaction(self, timeout):
        self.calls.append(("stop", timeout))
        self.active = False
        return {"accepted": True, "stop_confirmed": self.confirmed, "physical_completion_confirmed": False}


class Motion:
    def __init__(self):
        self.calls = []

    def stop(self, **kwargs):
        self.calls.append(("stop", kwargs))
        # Deliberately optimistic acknowledgment: the FSM must ignore this as physical proof.
        return {"accepted": True, "completion_confirmed": True}

    def emergency_stop(self, **kwargs):
        self.calls.append(("emergency", kwargs))
        return {"accepted": True}


class PreparedSession(Session):
    def __init__(self):
        super().__init__()
        self.prepared, self.borrowed = False, False
        self.planning_ready = True
        self.preparation_id = "owned-preparation-a"
        self.released = threading.Event()

    def snapshot(self):
        return {**super().snapshot(), "preparation_owned": self.prepared, "preparation_id": self.preparation_id,
                "preparation": {"id": self.preparation_id, "owned": self.prepared, "ready": self.prepared or self.borrowed,
                                "borrowed": self.borrowed, "pending": False},
                "planning_perception": {
                    "ready": (self.prepared or self.borrowed) and self.planning_ready}}

    def prepare_perception(self, timeout):
        self.calls.append(("prepare", timeout))
        self.prepared = not self.borrowed
        return self.snapshot()

    def stop_preparation(self, timeout, preparation_id):
        self.calls.append(("release-preparation", preparation_id))
        assert preparation_id == self.preparation_id
        self.prepared = False
        self.released.set()
        return self.snapshot()


class Perception:
    def __init__(self, clock):
        self.clock, self.sequence, self.distance = clock, 1, 2.2
        self.available, self.native_lock, self.target_lock = True, True, True
        self.track_id, self.epoch, self.age, self.frozen = 7, "vision-epoch-a", 0, False
        self.reason, self.context_id = "target_lost", "association-a"
        self.probe_start = False
        self.reassociated = False
        self.calls, self.acquire_hook = [], None

    def result(self):
        return {"available": self.available, "reason": self.reason, "target_lock_verified": self.target_lock,
                "native_target_lock_verified": self.native_lock,
                "native_target_evidence": ({"verified":False,"reason":"native_target_unavailable",
                                             "probe_start":True}
                    if self.probe_start and not self.native_lock
                    else {"unique_target": True, "native_angle_match": True}),
                "fullplan_probe_start": self.probe_start,
                "reassociated": self.reassociated,
                "target": {"track_id": self.track_id, "epoch": self.epoch, "age_ms": self.age,
                           "distance_m": self.distance, "range_verified": True, "sequence": self.sequence},
                "lock_context": {"association_evidence_id": self.context_id, "track_id": self.track_id,
                                 "epoch": self.epoch, "last_observation_mono": self.clock()}}

    def status(self):
        return {"motion_authorized": True, "missing_calibration": []}

    def acquire(self, utterance):
        self.calls.append(("acquire", utterance))
        if self.acquire_hook:
            self.acquire_hook()
        return self.result()

    def track(self, context):
        self.calls.append(("track", copy.deepcopy(context)))
        if not self.frozen:
            self.sequence += 1
        return self.result()


class DevelopmentPerception(Perception):
    def status(self):
        return {"motion_authorized": False,
                "missing_calibration": ["native_target_mapping_unverified"]}

    def prelock_call(self, utterance, *, vendor_head_search=None):
        self.calls.append(("prelock", utterance, copy.deepcopy(vendor_head_search)))
        return self.result()

    def track(self, context, development=False):
        self.calls.append(("track-development", copy.deepcopy(context), development))
        if not self.frozen:
            self.sequence += 1
        return self.result()


class ApproachControllerTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ros, self.session, self.motion = Ros(self.clock), Session(), Motion()
        self.perception = Perception(self.clock)
        self.controller = ApproachController(self.perception, self.session, self.ros, self.motion,
                                             clock=self.clock, auto_run=False)

    def start(self, **kwargs):
        return self.controller.start({"turn_id": "actual-user-turn", "session_id": "voice-session"},
                                     client_request_id=kwargs.pop("client_request_id", "one-request"), **kwargs)

    def running(self):
        result = self.start()
        self.assertEqual(result["state"], "acquiring")
        self.assertFalse(result["started"])
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "approaching")
        return self.controller.snapshot()

    def step(self, seconds=.25):
        self.clock.value += seconds
        self.ros.sensors["vehicle"]["sequence"] += 1
        if "odometry" in self.ros.sensors:
            self.ros.sensors["odometry"]["sequence"] += 1
        self.controller.tick()
        return self.controller.snapshot()

    def confirm_stop(self):
        self.session.confirmed, self.session.active, self.ros.confirmed = True, False, True

    def vendor_motion(self, polar):
        config = {"stop_distance_m": .3, "arrival_contract": {"vendor_stop_hold_distance_m": .3},
                  "development_motion": {"enabled": True, "perception_mode": "vendor_polar"}}
        self.ros.sensors.pop("scan")
        perception = ApproachPerception(None, None, None, lambda: polar, config=config, clock=self.clock)
        self.controller = ApproachController(perception, self.session, self.ros, self.motion,
                                             config=config, clock=self.clock, auto_run=False)

    def fixed_navigation(self):
        polar = {"valid": True, "distance_m": 1., "age_ms": 0., "azimuth_deg": 0., "received_mono": 100.}
        self.vendor_motion(polar)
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

    def test_vendor_target_motion_uses_vendor_arrival_and_fresh_physical_stop(self):
        polar = {"valid": True, "distance_m": 1.02, "age_ms": 0.}
        self.vendor_motion(polar)
        with self.assertRaisesRegex(ApproachError, "configured stop distance"):
            self.start(stop_distance_m=1.2)
        started = self.running()
        self.assertEqual(started["target"]["source"], "/audio_track/polar_target")
        polar["distance_m"] = .3
        self.ros.sensors["vehicle"]["left_speed_raw"] = 1
        self.ros.sensors["vehicle"]["received_mono"] = self.clock.value
        self.assertEqual(self.step()["state"], "approaching")
        self.assertEqual(self.motion.calls, [])

        polar["valid"] = False  # FullPlan may drop the visual target as it stops.
        self.session.feedback = 11
        self.assertEqual(self.step()["state"], "stopping")
        self.assertFalse(self.step()["completion_confirmed"])
        self.assertEqual(self.motion.calls[0][0], "stop")
        self.confirm_stop()
        self.assertEqual(self.step(.5)["state"], "arrived")

    def test_motion_checks_feedback_without_waiting_on_diagnostic_ros_queries(self):
        polar = {"valid": True, "distance_m": 1.02, "age_ms": 0.}
        self.vendor_motion(polar)
        self.ros.status = lambda: self.fail("motion consulted diagnostic ROS discovery")
        self.running()
        self.ros.sensors["vehicle"]["received_age_ms"] = 699.
        self.assertEqual(self.step(.1)["state"], "approaching")

        self.ros.sensors["vehicle"]["received_age_ms"] = 701.
        stopped = self.step(.1)
        self.assertEqual(stopped["reason"], "vehicle_feedback_unavailable")
        self.assertEqual(stopped["failure_sensors"]["vehicle"]["received_age_ms"], 701.)
        self.assertEqual(self.motion.calls[0][0], "stop")

    def test_vendor_target_must_be_fresh_for_call_and_remain_available(self):
        polar = {"valid": True, "distance_m": 1.02, "age_ms": 500.}
        self.vendor_motion(polar)
        self.assertTrue(self.start()["accepted"])
        self.assertEqual(self.step(.1)["last_acquire_retry_reason"], "native_target_time_mismatch")
        self.assertEqual(self.session.calls, [])
        polar["age_ms"] = 0.
        self.assertEqual(self.step()["state"], "approaching")
        polar["valid"] = False
        self.ros.sensors["vehicle"].update(left_speed_raw=1, received_mono=self.clock())
        stopped = self.step()
        self.assertEqual(stopped["state"], "stopping")
        self.assertEqual(stopped["reason"], "native_target_unavailable")
        self.assertEqual(self.motion.calls[0][0], "stop")

    def test_vendor_fullplan_tolerates_visual_restart_while_stationary(self):
        polar = {"valid": True, "distance_m": 1.12, "age_ms": 0.}
        self.vendor_motion(polar)
        self.running()
        polar["age_ms"] = 1100.
        self.assertEqual(self.step(1.1)["state"], "approaching")
        polar["valid"] = False
        self.assertEqual(self.step(.1)["state"], "approaching")
        polar.update(valid=True, distance_m=1.13, age_ms=0.)
        self.assertEqual(self.step(.1)["target"]["distance_m"], 1.13)
        self.assertEqual(self.motion.calls, [])
        polar["age_ms"] = 1100.
        self.assertEqual(self.step(.8)["reason"], "native_target_time_mismatch")

    def test_vendor_target_not_found_stops_during_startup(self):
        polar = {"valid": True, "distance_m": 1.12, "age_ms": 0.}
        self.vendor_motion(polar)
        self.running()
        polar["valid"] = False
        self.session.feedback = 12
        self.assertEqual(self.step(.1)["reason"], "native_target_not_found")

    def test_fullplan_started_requires_fresh_wheel_motion(self):
        accepted = self.running()
        self.assertTrue(accepted["native_start_accepted"])
        self.assertFalse(accepted["started"])
        self.assertFalse(self.step()["started"])
        self.ros.sensors["vehicle"].update(left_speed_raw=15, received_mono=99.)
        self.assertFalse(self.step()["started"])
        self.ros.sensors["vehicle"]["received_mono"] = self.clock() + .25
        self.assertTrue(self.step()["started"])

    def test_stop_distance_bounds_include_requested_thirty_centimetres(self):
        for distance in (.29, 2.01, float("nan")):
            with self.assertRaises(ApproachError) as raised:
                self.start(stop_distance_m=distance)
            self.assertEqual(raised.exception.code, "invalid_stop_distance")
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])
        self.assertEqual(self.controller.snapshot()["state"], "idle")
        self.assertEqual(self.start(stop_distance_m=.3)["state"], "acquiring")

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

    def test_development_unique_track_reassociation_renews_same_lock(self):
        self.perception = DevelopmentPerception(self.clock)
        self.controller = ApproachController(
            self.perception, self.session, self.ros, self.motion,
            config={"development_motion": {
                "enabled": True,
                "allow_unique_track_reassociation": True,
            }}, clock=self.clock, auto_run=False)

        self.start()
        self.controller.tick()
        self.perception.track_id = 8
        self.perception.reassociated = True
        result = self.step()

        self.assertEqual(result["state"], "approaching", result)
        self.assertEqual(result["target"]["track_id"], 8)
        events = [item for item in result["events"]
                  if item["event"] == "unique_target_reassociated"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["previous_track_id"], 7)
        self.assertEqual(events[0]["track_id"], 8)

    def test_default_stop_distance_comes_from_controller_config_and_override_is_explicit(self):
        self.controller.config["stop_distance_m"] = 1.6
        self.assertEqual(self.controller.snapshot()["arrival_contract"]["configured_stop_distance_m"], 1.6)
        accepted = self.start()
        self.assertEqual(accepted["stop_distance_m"], 1.6)
        self.assertEqual(accepted["arrival_contract"]["configured_range_m"], [1.4, 1.8])
        self.assertEqual(self.start()["operation_id"], accepted["operation_id"])
        self.setUp()
        self.controller.config["stop_distance_m"] = 1.6
        self.assertEqual(self.start(stop_distance_m=1.4)["stop_distance_m"], 1.4)

    def test_shipped_distance_contract_matches_project_goal_without_claiming_physical_arrival(self):
        config_path = Path(__file__).resolve().parents[1] / "config" / "dashboard.json"
        self.controller.config = json.loads(config_path.read_text(encoding="utf-8"))["person_approach"]
        contract = self.controller.snapshot()["arrival_contract"]
        self.assertEqual(contract["configured_stop_distance_m"], .5)
        self.assertEqual(contract["target_range_m"], [.45, .55])
        self.assertEqual(contract["vendor_stop_hold_distance_m"], .5)
        self.assertTrue(contract["target_contract_compatible"])
        self.assertEqual(contract["mismatch_reasons"], [])
        self.assertEqual(contract["evidence_scope"], "configuration_only")
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])

    def test_native_stop_at_135_does_not_prove_configured_arrival(self):
        self.controller.config["stop_distance_m"] = 1.6
        self.running()
        self.perception.distance = 1.35
        self.session.feedback = 11
        self.step()
        self.confirm_stop()
        result = self.step(4.1)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "arrival_range_unconfirmed")
        self.assertFalse(result["completion_confirmed"])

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

    def test_motion_disabled_perception_profile_blocks_before_native_preparation(self):
        self.perception.status = lambda: {
            "motion_authorized": False,
            "deployable": False,
            "motion_allowed": False,
            "missing_calibration": [],
        }
        result = self.start()
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "perception_profile_motion_not_authorized")
        self.assertEqual(result["blocking_reasons"], ["perception_profile_motion_not_authorized"])
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])
        self.assertEqual(self.perception.calls, [])

    def test_terminal_foreign_goal_does_not_hide_an_active_business_full_session(self):
        self.ros.sensors["business"]["in_audio_track"] = 1
        result = self.start()
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "native_session_busy")
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])

    def test_foreign_full_is_rechecked_after_acquisition_but_owned_running_is_not_misclassified(self):
        self.perception.acquire_hook = lambda: self.ros.sensors["business"].update(in_audio_track=1)
        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "native_session_busy")
        self.assertEqual(self.session.calls, [])
        self.setUp()
        self.running()
        self.ros.sensors["business"]["in_audio_track"] = 1
        self.assertEqual(self.step()["state"], "approaching")
        self.assertEqual(self.motion.calls, [])

    def test_idle_is_passive_and_start_is_idempotent_without_moving_before_acquisition(self):
        idle = self.controller.snapshot()
        self.assertEqual(idle["state"], "idle")
        self.assertFalse(idle["travel_limit_fallback_verified"])
        first = self.start()
        self.assertEqual(self.ros.snapshot_options,
                         [{"include_transforms": False, "include_histories": False}])
        self.assertEqual(self.start()["operation_id"], first["operation_id"])
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])
        with self.assertRaisesRegex(ApproachError, "different approach parameters"):
            self.start(stop_distance_m=1.5)
        with self.assertRaises(ApproachError):
            self.start(client_request_id="another-request")

    def test_wheel_charger_and_freshness_gates_never_start_native(self):
        for change, expected in [
            ({"is_on_car": 0}, "not_on_vehicle"),
            ({"is_charging": 1}, "charging_or_charger_state_unverified"),
            ({"is_on_charger": None}, "charging_or_charger_state_unverified"),
            ({"received_age_ms": 3001}, "business_state_unavailable"),
        ]:
            with self.subTest(expected=expected):
                self.ros.sensors["business"] = {"is_on_car": 1, "is_charging": 0, "is_on_charger": 0, "received_age_ms": 0, **change}
                result = self.start(client_request_id=str(change))
                self.assertEqual(result["state"], "blocked")
                self.assertEqual(result["reason"], expected)
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.perception.calls, [])

    def test_native_does_not_require_map_but_does_require_proven_target_lock(self):
        self.perception.native_lock = False
        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "native_target_lock_unverified")
        self.assertEqual(self.session.calls, [])
        self.perception.native_lock = True
        self.start(client_request_id="proof-now-present")
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "approaching")
        self.assertEqual(self.session.calls, [("start", 2)])

    def test_preconditions_are_rechecked_after_potentially_slow_acquisition(self):
        self.perception.acquire_hook = lambda: self.ros.sensors["business"].update(is_charging=1)
        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "blocked")
        self.assertEqual(self.session.calls, [])

    def test_native_foreign_or_pending_session_is_not_stolen(self):
        self.session.active = True
        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["reason"], "native_session_busy")
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.motion.calls, [])

    def test_feedback11_and_http_ack_do_not_mean_arrived(self):
        self.running()
        self.perception.distance, self.session.feedback = 1.3, 11
        stopped = self.step()
        self.assertEqual(stopped["state"], "stopping")
        self.assertFalse(stopped["completion_confirmed"])
        self.assertEqual([call[0] for call in self.session.calls], ["start", "stop"])
        self.assertEqual([call[0] for call in self.motion.calls], ["stop"])
        self.step(.3)
        self.step(.3)
        self.assertEqual(self.controller.snapshot()["state"], "stopping")
        self.confirm_stop()
        final = self.step(.3)
        self.assertEqual(final["state"], "arrived")
        self.assertTrue(final["physical_stop_confirmed"])
        self.assertTrue(final["completion_confirmed"])
        self.assertFalse(final["target_distance_is_exact"])

    def test_range_stop_without_feedback11_needs_new_stable_measurements(self):
        self.running()
        self.perception.distance = 1.2
        self.step()
        self.confirm_stop()
        self.assertEqual(self.step(.1)["state"], "stopping")
        self.step(.25)
        self.step(.25)
        self.assertEqual(self.controller.snapshot()["state"], "arrived")

    def test_feedback12_fails_and_still_cancels_native_and_sends_motion_stop(self):
        self.running()
        self.session.feedback = 12
        self.step()
        self.assertEqual(self.controller.snapshot()["reason"], "native_target_not_found")
        self.confirm_stop()
        self.assertEqual(self.step(.6)["state"], "failed")
        self.assertEqual(self.controller.snapshot()["reason"], "native_target_not_found")
        self.assertFalse(self.controller.snapshot()["completion_confirmed"])

    def test_feedback11_at_wrong_range_cannot_claim_arrival_even_when_stopped(self):
        self.running()
        self.session.feedback = 11
        self.step()
        self.confirm_stop()
        result = self.step(4.1)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "arrival_range_unconfirmed")
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertEqual([call[0] for call in self.motion.calls], ["stop"])

    def test_lock_renewal_keeps_identity_while_extending_provider_observation_time(self):
        self.running()
        self.step(.2)
        self.step(.2)
        contexts = [call[1] for call in self.perception.calls if call[0] == "track"]
        self.assertEqual(contexts[0]["last_observation_mono"], 100)
        self.assertAlmostEqual(contexts[1]["last_observation_mono"], 100.2)
        self.assertEqual(contexts[0]["association_evidence_id"], contexts[1]["association_evidence_id"])

    def test_target_loss_staleness_identity_epoch_or_lock_changes_stop_without_reacquiring(self):
        for attribute, value, expected in [
            ("available", False, "target_lost"), ("age", 701, "target_range_unavailable"),
            ("track_id", 8, "target_identity_changed"), ("epoch", "new-epoch", "target_identity_changed"),
            ("native_lock", False, "native_target_lock_unverified"), ("context_id", "other-association", "target_lock_context_changed"),
        ]:
            with self.subTest(attribute=attribute):
                self.setUp()
                self.running()
                setattr(self.perception, attribute, value)
                result = self.step()
                self.assertEqual(result["state"], "stopping")
                self.assertEqual(result["reason"], expected)
                self.assertEqual(sum(call[0] == "acquire" for call in self.perception.calls), 1)
                self.assertEqual(sum(call[0] == "start" for call in self.session.calls), 1)

    def test_scan_loss_during_arrival_confirmation_cannot_become_success(self):
        self.running()
        self.perception.distance = 1.3
        self.step()
        self.confirm_stop()
        self.ros.sensors["scan"]["age_ms"] = 1000
        result = self.step(.6)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "scan_unavailable")
        self.assertEqual(result["failure_sensors"]["scan"]["age_ms"], 1000)
        self.assertEqual(result["failure_sensor_limits"]["scan_max_age_ms"], 700)

    def test_cancellation_stops_whole_session_once_and_requires_post_request_feedback(self):
        self.running()
        before = self.ros.sensors["vehicle"]["sequence"]
        result = self.controller.cancel("user stop")
        self.controller.cancel("user stop again")
        self.assertEqual(result["state"], "stopping")
        self.assertEqual(sum(call[0] == "stop" for call in self.session.calls), 1)
        self.assertEqual(sum(call[0] == "stop" for call in self.motion.calls), 1)
        self.confirm_stop()
        self.clock.value += .6
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "stopping", "old stopped data cannot satisfy fresh_stopped")
        result = self.step(.1)
        self.assertEqual(result["state"], "cancelled")
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertEqual(self.ros.calls[-1], (before, 100))

    def test_stop_timeout_escalates_and_latches_against_another_start(self):
        self.running()
        self.controller.cancel("stop requested")
        result = self.step(4.1)
        self.assertEqual(result["state"], "stop_unconfirmed")
        self.assertFalse(result["completion_confirmed"])
        self.assertEqual([call[0] for call in self.motion.calls], ["stop", "emergency"])
        result = self.start(client_request_id="do-not-resume")
        self.assertEqual(result["reason"], "previous_stop_unconfirmed")
        self.assertEqual(sum(call[0] == "start" for call in self.session.calls), 1)

    def test_cold_odom_can_start_only_with_verified_speed_bound_then_must_appear(self):
        self.ros.sensors.pop("odometry")
        self.assertEqual(self.start()["reason"], "travel_limit_evidence_unavailable")
        self.controller.config.update(verified_max_speed_m_s=.3,
            motion_profile_evidence={"verified": False, "evidence_id": None,
                                     "native_profile_sha256": "test-proof"})
        self.assertEqual(self.start(client_request_id="unverified-speed")["reason"],
                         "travel_limit_evidence_unavailable")
        self.controller.config["motion_profile_evidence"].update(
            verified=True, evidence_id="synthetic-speed-bound:test")
        self.assertTrue(self.controller.snapshot()["travel_limit_fallback_verified"])
        self.start(client_request_id="cold-odom-allowed")
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "approaching")
        self.assertEqual(self.step(2.1)["reason"], "odometry_unavailable")

    def test_development_can_use_bounded_fullplan_time_when_odom_is_missing(self):
        self.ros.sensors.pop("odometry")
        self.perception = DevelopmentPerception(self.clock)
        self.controller = ApproachController(
            self.perception, self.session, self.ros, self.motion,
            config={
                "development_motion": {
                    "enabled": True,
                    "allow_time_bound_without_odom": True,
                },
                "verified_max_speed_m_s": .3,
                "motion_profile_evidence": {
                    "verified": False,
                    "source": "vendor/planner_params.yaml",
                    "profile": "native-wheel-FullPlan",
                },
            }, clock=self.clock, auto_run=False)

        self.start()
        self.controller.tick()
        result = self.step(2.1)

        self.assertEqual(result["state"], "approaching", result)
        self.assertAlmostEqual(result["travel_upper_bound_m"], .63)
        self.assertEqual(result["distance_travelled_scope"],
                         "vendor configured speed multiplied by elapsed FullPlan time")
        self.assertEqual(sum(item["event"] == "odometry_time_bound_fallback"
                             for item in result["events"]), 1)

    def test_odom_loss_after_readiness_has_no_new_cold_start_grace(self):
        self.running()
        self.ros.sensors.pop("odometry")
        self.assertEqual(self.step(.1)["reason"], "odometry_unavailable")

    def test_fullplan_receipt_timed_odometry_replaces_elapsed_budget_for_covered_motion(self):
        self.vendor_motion({"valid": True, "distance_m": .8, "age_ms": 0.})
        self.controller.config.update(max_distance_m=3., verified_max_speed_m_s=.3,
            motion_profile_evidence={"verified": True, "evidence_id": "test-speed-bound"})
        self.controller.config["development_motion"]["allow_time_bound_without_odom"] = True
        odom = self.ros.sensors["odometry"]
        odom.update(topic="/audio_track/odom_combined", header_stamp_seconds=0., timestamp_valid=False,
                    received_age_ms=0., received_mono=99.9, position=[2., 0., 0.])
        self.running()
        self.assertEqual(self.step(.1)["travel_limit_method"], "vendor_config_time_upper_bound")

        odom.update(received_mono=self.clock.value+.1, position=[0., 0., 0.])
        self.step(.1)
        for index in range(1, 21):
            odom.update(received_mono=self.clock.value+.5, position=[index*.075, 0., 0.])
            result = self.step(.5)
        self.assertEqual(result["state"], "approaching", result)
        self.assertAlmostEqual(result["distance_travelled_m"], 1.5)
        self.assertAlmostEqual(result["travel_upper_bound_m"], 1.56)
        self.assertEqual(result["travel_limit_method"], "vendor_odometry_with_time_bound_for_gaps")

        odom["received_age_ms"] = 1000
        result = self.step(1.)
        self.assertAlmostEqual(result["travel_upper_bound_m"], 1.86)
        odom.update(received_age_ms=0., received_mono=self.clock.value+.1, position=[1.6, 0., 0.])
        result = self.step(.1)
        self.assertAlmostEqual(result["travel_upper_bound_m"], 1.89)
        self.session.feedback = 11
        self.step(.1)
        self.confirm_stop()
        result = self.step(.6)
        self.assertEqual(result["state"], "arrived")
        self.assertAlmostEqual(result["travel_upper_bound_m"], 2.1)

    def test_limits_include_time_waiting_for_native_acceptance(self):
        self.controller.config.update(max_duration_seconds=1)
        self.session.start_hook = lambda: setattr(self.clock, "value", self.clock.value + 1.5)
        self.running()
        self.assertEqual(self.step(.1)["reason"], "fullplan_no_wheel_motion")

    def test_ros_provider_exception_still_requests_stop_and_reaches_bounded_emergency(self):
        self.running()
        self.ros.sensor_snapshot = mock.Mock(side_effect=RuntimeError("ROS disconnected"))
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "stopping")
        self.assertEqual([call[0] for call in self.session.calls], ["start", "stop"])
        self.assertEqual([call[0] for call in self.motion.calls], ["stop"])
        self.clock.value += 4.1
        self.ros.fresh_stopped = mock.Mock(side_effect=RuntimeError("no feedback"))
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "stop_unconfirmed")
        self.assertEqual(self.motion.calls[-1][0], "emergency")

    def test_measured_path_or_conservative_time_upper_bound_enforces_distance_budget(self):
        self.controller.config["max_distance_m"] = .4
        self.running()
        self.ros.sensors["odometry"]["position"][0] = .5
        self.assertEqual(self.step()["reason"], "approach_distance_limit")
        self.assertAlmostEqual(self.controller.snapshot()["distance_travelled_m"], .5)
        self.setUp()
        self.controller.config.update(max_distance_m=.1, verified_max_speed_m_s=.3,
            motion_profile_evidence={"verified": True, "evidence_id": "synthetic-speed-bound:test"})
        self.running()
        result = self.step(.4)
        self.assertEqual(result["reason"], "approach_distance_limit")
        self.assertAlmostEqual(result["travel_upper_bound_m"], .12)
        self.assertEqual(result["distance_travelled_m"], 0)

    def test_elapsed_deadline_and_too_close_target_issue_stop(self):
        self.controller.config["max_duration_seconds"] = .1
        self.running()
        self.assertEqual(self.step(.2)["reason"], "fullplan_no_wheel_motion")
        self.setUp()
        self.running()
        self.perception.distance = .4
        self.assertEqual(self.step()["reason"], "target_too_close")
        self.assertEqual([call[0] for call in self.motion.calls], ["stop", "emergency"])

    def test_repeated_cached_range_cannot_satisfy_arrival_stability(self):
        self.running()
        self.perception.distance, self.perception.frozen = 1.3, True
        self.step()
        self.confirm_stop()
        self.step(.25)
        self.step(.25)
        self.assertEqual(self.step(.25)["state"], "stopping")
        self.assertEqual(self.step(4)["state"], "failed")

    def test_close_stops_owned_operation_and_prevents_new_start(self):
        self.running()
        self.confirm_stop()

        def advance(seconds):
            self.clock.value += seconds
            self.ros.sensors["vehicle"]["sequence"] += 1

        with mock.patch("approach_person.time.sleep", side_effect=advance):
            result = self.controller.close()
        self.assertEqual(result["state"], "cancelled")
        with self.assertRaises(ApproachError):
            self.start(client_request_id="after-close")

    def test_cancellation_while_native_start_is_pending_stops_the_late_owned_session(self):
        entered, release = threading.Event(), threading.Event()
        self.session.start_hook = lambda: (entered.set(), release.wait(2))
        self.start()
        worker = threading.Thread(target=self.controller.tick)
        worker.start()
        self.assertTrue(entered.wait(1))
        cancel = threading.Thread(target=lambda: self.controller.cancel("cancel pending start"))
        cancel.start()
        for _ in range(100):
            if self.controller.snapshot()["state"] == "stopping":
                break
            threading.Event().wait(.001)
        release.set()
        worker.join(2)
        cancel.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(cancel.is_alive())
        self.assertEqual(self.controller.snapshot()["state"], "stopping")
        self.assertEqual([call[0] for call in self.session.calls], ["start", "stop", "stop"])
        self.assertFalse(self.session.active, "a stop sent before late acceptance must be repeated afterward")
        requests = [call[1]["client_request_id"] for call in self.motion.calls if call[0] == "stop"]
        self.assertEqual(len(set(requests)), 2, "late-start cleanup cannot replay an already cached MOTION_STOP")
        self.assertFalse(self.controller.snapshot()["completion_confirmed"])

    def test_blocked_native_stop_never_delays_motion_stop_dispatch(self):
        self.running()
        entered, release, motion_sent = threading.Event(), threading.Event(), threading.Event()
        normal_stop = self.session.stop_interaction

        def blocked_stop(timeout):
            receipt = normal_stop(timeout)
            entered.set()
            release.wait(2)
            return receipt

        normal_motion = self.motion.stop

        def observe_motion(**kwargs):
            motion_sent.set()
            return normal_motion(**kwargs)

        self.session.stop_interaction = blocked_stop
        self.motion.stop = observe_motion
        try:
            result = self.controller.cancel("immediate user stop")
            self.assertTrue(entered.wait(.5))
            self.assertTrue(motion_sent.wait(.5), "MOTION_STOP must be sent while native Stop is still blocked")
            self.assertFalse(release.is_set())
            self.assertEqual(result["state"], "stopping")
            self.assertEqual(self.controller.snapshot()["native_stop_state"], "pending")
            with self.assertRaises(ApproachError):
                self.start(client_request_id="no-preemption-during-stop")
        finally:
            release.set()
            for thread in list(self.controller.stop_threads):
                thread.join(1)

    def test_stop_dispatch_does_not_query_ros_or_wait_for_transform_lookup(self):
        self.running()
        self.ros.sensor_snapshot = mock.Mock(side_effect=AssertionError("stop must not query ROS"))
        result = self.controller.cancel("urgent stop")
        self.assertEqual(result["state"], "stopping")
        self.ros.sensor_snapshot.assert_not_called()
        self.assertEqual([call[0] for call in self.motion.calls], ["stop"])
        self.assertEqual([call[0] for call in self.session.calls], ["start", "stop"])

    def test_stop_ack_and_stationarity_cannot_release_outstanding_acceptance_or_cleanup(self):
        self.running()
        self.controller.cancel("stop pending acceptance")
        self.confirm_stop()
        self.session.acceptance_outstanding = True
        result = self.step(.6)
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertFalse(result["native_stop_confirmed"])
        self.assertEqual(result["state"], "stopping")
        with self.assertRaises(ApproachError):
            self.start(client_request_id="cannot-replace-late-goal")
        self.session.acceptance_outstanding = False
        self.session.cleanup_pending = True
        self.assertEqual(self.step(.1)["state"], "stopping")
        self.session.cleanup_pending = False
        self.assertEqual(self.step(.1)["state"], "cancelled")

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

    def test_failed_acquisition_releases_only_owned_preparation_token(self):
        self.controller.session = self.session = PreparedSession()
        self.controller.config["perception_warmup_seconds"] = 0
        self.perception.native_lock = False
        self.start()
        self.controller.tick()
        self.assertEqual(self.session.calls, [("prepare", 2), ("release-preparation", "owned-preparation-a")])
        self.assertFalse(self.session.prepared)
        self.assertEqual(self.motion.calls, [])
        self.assertEqual(self.controller.snapshot()["state"], "blocked")

    def test_borrowed_external_preparation_is_never_released(self):
        self.controller.session = self.session = PreparedSession()
        self.session.borrowed = True
        self.controller.config["perception_warmup_seconds"] = 0
        self.perception.native_lock = False
        self.start()
        self.controller.tick()
        self.assertEqual(self.session.calls, [("prepare", 2)])
        self.assertTrue(self.session.borrowed)

    def test_preparation_warms_before_full_and_releases_after_native_and_physical_stop(self):
        self.controller.session = self.session = PreparedSession()
        self.start()
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "warming")
        self.assertEqual(self.session.calls, [("prepare", 2)])
        self.step(.31)
        self.assertEqual(self.controller.snapshot()["state"], "approaching")
        self.controller.cancel("stop full session")
        self.assertFalse(self.session.released.is_set(), "ack alone cannot release Full's perception")
        self.confirm_stop()
        self.step(.6)
        self.assertTrue(self.session.released.wait(.5))
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "cancelled")
        self.assertEqual(self.session.calls[-1], ("release-preparation", "owned-preparation-a"))

    def test_fullplan_waits_only_when_planning_cloud_is_not_ready(self):
        self.vendor_motion({"valid": True, "distance_m": 1.02, "age_ms": 0.})
        self.controller.session = self.session = PreparedSession()
        self.controller.config["perception_warmup_seconds"] = 0
        self.session.planning_ready = False
        self.start()

        self.controller.tick()

        waiting = self.controller.snapshot()
        self.assertEqual(waiting["state"], "acquiring")
        self.assertEqual(waiting["last_acquire_retry_reason"], "planning_perception_unavailable")
        self.assertFalse(any(call[0] == "start" for call in self.session.calls))
        self.session.planning_ready = True
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "approaching")

    def test_cancel_during_preparation_releases_late_token_without_starting_full(self):
        self.controller.session = self.session = PreparedSession()
        entered, release = threading.Event(), threading.Event()
        normal_prepare = self.session.prepare_perception

        def blocked_prepare(timeout):
            entered.set()
            release.wait(2)
            return normal_prepare(timeout)

        self.session.prepare_perception = blocked_prepare
        self.start()
        worker = threading.Thread(target=self.controller.tick)
        worker.start()
        try:
            self.assertTrue(entered.wait(.5))
            self.controller.cancel("cancel preparation")
            self.assertEqual(self.controller.snapshot()["state"], "stopping")
            self.assertEqual([call[0] for call in self.motion.calls], ["stop"])
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.confirm_stop()
        self.step(.6)
        self.assertTrue(self.session.released.wait(.5))
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "cancelled")
        self.assertFalse(any(call[0] == "start" for call in self.session.calls))
        self.assertEqual(self.session.calls[-1], ("release-preparation", "owned-preparation-a"))

    def test_speed_upper_bound_includes_stop_latency_until_stop_is_proven(self):
        self.controller.config.update(max_distance_m=.5, verified_max_speed_m_s=.3,
            motion_profile_evidence={"verified": True, "evidence_id": "synthetic-speed-bound:test"})
        self.running()
        self.controller.cancel("stop requested")
        self.step(.6)
        result = self.step(1.2)
        self.assertAlmostEqual(result["travel_upper_bound_m"], .54)
        self.assertEqual(self.motion.calls[-1][0], "emergency")
        self.confirm_stop()
        result = self.step(.1)
        self.assertEqual(result["state"], "cancelled")
        self.assertAlmostEqual(result["travel_upper_bound_m"], .57)


if __name__ == "__main__":
    unittest.main()
