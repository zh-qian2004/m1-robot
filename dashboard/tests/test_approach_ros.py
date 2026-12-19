"""Approach transport tests use synthesized messages and never contact a robot."""
import sys
import unittest
import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_ros import (ApproachRosTransport, ApproachTransportError,
                          _BusinessParameterPoller, _LidarRecovery, _RosBackend,
                          BUSINESS_PARAMETER_NAMES)


class Clock:
    value = 100.0

    def __call__(self):
        return self.value


class Backend:
    def __init__(self, owner):
        self.owner = owner
        self.calls = []
        self.started = False
        self.lookups = []

    def start(self):
        self.started = True

    def close(self):
        self.started = False

    def discovery(self):
        return {"ros_online": self.started, "nav_server_available": True,
                "navigation_lifecycle": "active", "context_isolated": True}

    def lookup_transform(self, target, source, stamp):
        self.lookups.append((target, source, stamp))
        return {"available": True, "translation": [0, 0, 0], "rotation": [0, 0, 0, 1],
                "requested_stamp_seconds": stamp}

    def navigate(self, goal, identifier):
        self.calls.append(("navigate", identifier, goal))
        self.owner.goal_handle = object()
        self.owner.goal.update(state="executing", accepted=True)

    def cancel(self, handle):
        self.calls.append(("cancel", handle))
        self.owner.goal.update(state="canceled", cancel_accepted=True)


class ApproachRosTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.transport = ApproachRosTransport(clock=self.clock, backend_factory=Backend)
        self.transport.start()
        self.addCleanup(self.transport.close)

    def ready(self):
        self.transport.config.update(wheel_navigation_verified=True, map_quality_verified=True)
        self.transport.observe_business({"is_on_car": 1, "is_on_charger": 0, "is_charging": 0})
        self.transport.observe_scan([1, 2, 3], frame_id="laser_frame", angle_min=-1, angle_increment=1,
            range_min=.01, range_max=15, stamp_seconds=1000, ros_now_seconds=1000)
        self.transport.observe_pose(frame_id="map", position=[0, 0, 0], quaternion=[0, 0, 0, 1],
            stamp_seconds=1000, ros_now_seconds=1000)
        self.transport.observe_map(frame_id="map", width=20, height=20, resolution=.05, unknown_fraction=.1,
            stamp_seconds=990, ros_now_seconds=1000)

    def test_motion_snapshot_skips_geometry_without_changing_diagnostic_data(self):
        self.ready()
        motion = self.transport.sensor_snapshot(include_transforms=False, include_histories=False,
                                                cache_keys=("business", "vehicle", "pose"))
        self.assertEqual(motion["business"]["is_on_car"], 1)
        self.assertIn("pose", motion)
        self.assertNotIn("scan", motion)
        self.assertNotIn("map", motion)
        self.assertIn("scan", self.transport.sensor_snapshot())

    def test_start_is_read_only_and_unknown_wheel_capability_stays_blocked(self):
        status = self.transport.status()
        self.assertFalse(status["ready"])
        self.assertIn("wheel_navigation_not_verified", status["blocking_reasons"])
        self.assertFalse(status["mapping_ready"])
        self.assertEqual(self.transport.backend.calls, [])

    def test_navigation_goal_is_inspected_and_cancelled_by_owner(self):
        self.ready()
        pose = {"frame_id": "map", "x": 1., "y": 2., "yaw": .5}
        goal = self.transport.navigate(pose, owner_id="approach-1")
        self.assertEqual(goal["goal"], pose)
        self.assertIsNone(self.transport.navigation_snapshot("other-approach"))
        self.assertFalse(self.transport.cancel(owner_id="other-approach")["requested"])
        self.assertEqual(self.transport.navigation_snapshot("approach-1")["state"], "executing")
        self.assertTrue(self.transport.cancel(owner_id="approach-1")["requested"])
        self.assertEqual(self.transport.navigation_snapshot("approach-1")["state"], "canceled")

    def test_motion_online_uses_feedback_worker_instead_of_geometry_discovery(self):
        self.transport.backend.discovery = lambda: self.fail("blocked geometry executor was queried")
        self.transport.backend.motion_ros_online = lambda: True
        self.assertTrue(self.transport.motion_ros_online())

    def test_camera_header_subscription_is_lazy_renewed_and_removed(self):
        backend = _RosBackend(self.transport)
        backend.thread = NS(is_alive=lambda: True)
        backend.node = Mock()
        backend.camera_source_spec = (object(), "/camera/image_nv12", object(), object())

        backend._update_camera_source_subscription()
        backend.node.create_subscription.assert_not_called()
        self.assertTrue(backend.request_camera_source_headers())
        backend._update_camera_source_subscription()
        backend.node.create_subscription.assert_called_once_with(*backend.camera_source_spec)

        self.clock.value += 2
        self.assertTrue(backend.request_camera_source_headers())
        self.clock.value += 2
        backend._update_camera_source_subscription()
        backend.node.create_subscription.assert_called_once()
        backend.node.destroy_subscription.assert_not_called()

        self.clock.value += 1
        backend._update_camera_source_subscription()
        backend.node.destroy_subscription.assert_called_once_with(backend.node.create_subscription.return_value)
        self.assertIsNone(backend.camera_source_subscription)

        self.assertTrue(backend.request_camera_source_headers())
        backend._update_camera_source_subscription()
        self.assertEqual(backend.node.create_subscription.call_count, 2)

    def test_cached_header_does_not_count_as_a_fresh_diagnostic_sample(self):
        def header(frame_id):
            return self.transport.observe_camera_source_header(frame_id=frame_id, width=640, height=640,
                encoding="nv12_shm", stamp_seconds=1000, ros_now_seconds=1000)

        header("cached")
        self.transport.backend.request_camera_source_headers = Mock(return_value=False)
        self.assertFalse(self.transport.collect_camera_source_header())
        self.transport.backend.request_camera_source_headers.side_effect = lambda: header("new")
        self.assertTrue(self.transport.collect_camera_source_header())
        self.assertEqual(self.transport.sensor_snapshot()["camera_source_header"]["frame_id"], "new")

    def test_scan_keeps_raw_angles_unknown_rays_and_header_time(self):
        self.transport.observe_scan([1, float("inf"), float("nan"), .001, 3], frame_id="laser_frame",
            angle_min=-3.14, angle_increment=.1, range_min=.01, range_max=15,
            stamp_seconds=999.9, ros_now_seconds=1000)
        scan = self.transport.sensor_snapshot()["scan"]
        self.assertEqual(scan["ranges"], [1, None, None, None, 3])
        self.assertEqual(scan["valid_count"], 2)
        self.assertEqual(scan["positive_infinity_indices"], [1])
        self.assertEqual(scan["positive_infinity_count"], 1)
        self.assertEqual(scan["unknown_indices"], [2, 3])
        self.assertEqual(scan["unknown_count"], 2)
        self.assertFalse(scan["positive_infinity_semantics_verified"])
        self.assertEqual(scan["frame_id"], "laser_frame")
        self.assertAlmostEqual(scan["age_ms"], 100)
        self.assertTrue(scan["timestamp_valid"])
        self.assertIn(("base_link", "laser_frame", 999.9), self.transport.backend.lookups)

    def test_camera_info_does_not_claim_optical_axes_or_detector_timestamp(self):
        self.transport.observe_camera(frame_id="camera_link", width=640, height=480,
            k=[500, 0, 320, 0, 500, 240, 0, 0, 1], stamp_seconds=1234, ros_now_seconds=1234.05)
        result = self.transport.sensor_snapshot()
        self.assertFalse(result["camera"]["optical_axes_verified"])
        self.assertFalse(result["microphone_to_base_verified"])
        self.assertIn("not proof", result["camera"]["timestamp_note"])
        self.assertIn(("base_link", "camera_link", 1234), self.transport.backend.lookups)

    def test_navigation_requires_wheel_readiness_map_pose_and_not_charging(self):
        self.ready()
        self.assertTrue(self.transport.status()["ready"])
        self.transport.observe_business({"is_on_car": 0, "is_on_charger": 1, "is_charging": 1})
        with self.assertRaises(ApproachTransportError):
            self.transport.navigate({"x": 1, "y": 0, "yaw": 0}, timeout=0)
        self.assertEqual(self.transport.backend.calls, [])
        self.transport.observe_business({"is_on_car": 1, "is_on_charger": 0, "is_charging": 0})
        self.clock.value += 1
        self.assertIn("scan_unavailable", self.transport.status()["blocking_reasons"])
        self.assertIn("map_pose_unavailable", self.transport.status()["blocking_reasons"])

    def test_goal_is_map_only_and_cancel_never_uses_another_owners_goal(self):
        self.ready()
        with self.assertRaises(ApproachTransportError) as error:
            self.transport.navigate({"frame_id": "base_link", "x": 1, "y": 0, "yaw": 0})
        self.assertEqual(error.exception.status_code, 422)
        goal = self.transport.navigate({"x": 1, "y": 0, "yaw": 0}, timeout=0)
        self.assertEqual(goal["state"], "executing")
        self.assertFalse(goal["arrival_confirmed"])
        handle = self.transport.goal_handle
        self.transport.cancel()
        self.assertEqual(self.transport.backend.calls[-1], ("cancel", handle))
        self.assertFalse(self.transport.cancel()["requested"])

    def vehicle(self, *, speed=0, mileage=100, fault=0):
        self.transport.observe_vehicle([0, mileage, mileage, speed, speed, fault, 0, 1])

    def test_stop_needs_distinct_new_messages_spanning_half_second(self):
        self.vehicle()
        baseline = self.transport.sensor_snapshot()["vehicle"]["sequence"]
        start = self.clock.value
        for delta in (.05, .30):
            self.clock.value = start + delta
            self.vehicle()
        self.assertFalse(self.transport.fresh_stopped(baseline, since_mono=start)["confirmed"])
        self.clock.value = start + .56
        self.vehicle()
        result = self.transport.fresh_stopped(baseline, since_mono=start)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["stationary_samples"], 3)
        self.assertGreaterEqual(result["span_seconds"], .5)
        for _ in range(20):
            self.assertEqual(self.transport.fresh_stopped(baseline, since_mono=start)["stationary_samples"], 3)
        self.clock.value += .51
        self.assertFalse(self.transport.fresh_stopped(baseline, since_mono=start)["confirmed"])

    def test_stop_fails_on_mileage_drift_fault_missing_baseline_or_feedback_gap(self):
        self.assertFalse(self.transport.fresh_stopped(0)["confirmed"])
        start = self.clock.value
        for index in range(4):
            self.clock.value = start + .2*index
            self.vehicle(mileage=100+index)
        self.assertFalse(self.transport.fresh_stopped(0, since_mono=start)["confirmed"])
        self.clock.value += .2
        self.vehicle(fault=1)
        self.assertFalse(self.transport.fresh_stopped(0, since_mono=start)["confirmed"])
        self.clock.value += 1
        self.vehicle()
        self.assertFalse(self.transport.fresh_stopped(0, since_mono=start)["confirmed"])

    def test_missing_acquisition_time_is_explicit_and_does_not_make_navigation_ready(self):
        self.ready()
        self.transport.observe_scan([1, 2], frame_id="laser_frame", angle_min=0, angle_increment=.1,
                                    range_min=.01, range_max=15)
        scan = self.transport.sensor_snapshot()["scan"]
        self.assertFalse(scan["timestamp_valid"])
        self.assertEqual(scan["timestamp_source"], "local_receipt_only")
        self.assertIn("scan_unavailable", self.transport.status()["blocking_reasons"])

    def test_native_odometry_is_optional_prestart_but_exposes_real_frame_and_si_fields(self):
        self.ready()
        self.assertTrue(self.transport.status()["ready"])
        self.assertNotIn("odometry", self.transport.sensor_snapshot())
        self.assertTrue(self.transport.observe_odometry(frame_id="odom_combined", child_frame_id="base_link",
            position=[.12, -.01, 0], quaternion=[0, 0, 0, 1], linear_velocity=[.03, 0, 0],
            angular_velocity=[0, 0, .1], stamp_seconds=999.9, ros_now_seconds=1000))
        item = self.transport.sensor_snapshot()["odometry"]
        self.assertEqual(item["frame_id"], "odom_combined")
        self.assertEqual(item["position_unit"], "m")
        self.assertAlmostEqual(item["age_ms"], 100)
        self.assertEqual(item["sequence"], 1)
        self.assertFalse(self.transport.observe_odometry(frame_id="odom_combined", child_frame_id="base_link",
            position=[float("nan"), 0, 0], quaternion=[0, 0, 0, 1], linear_velocity=[0, 0, 0], angular_velocity=[0, 0, 0]))
        self.assertEqual(self.transport.sensor_snapshot()["odometry"]["sequence"], 1)

    def test_vehicle_history_is_bounded_and_detached(self):
        for index in range(150):
            self.clock.value += .01
            self.vehicle(mileage=index)
        history = self.transport.sensor_snapshot()["vehicle_history"]
        self.assertEqual(len(history), 100)
        self.assertEqual(history[0]["sequence"], 51)
        history[-1]["left_mileage_raw"] = -100
        self.assertEqual(self.transport.sensor_snapshot()["vehicle"]["left_mileage_raw"], 149)

    def test_camera_source_header_history_retains_exact_id_and_time_without_images(self):
        for index in range(105):
            self.clock.value += .01
            self.assertTrue(self.transport.observe_camera_source_header(frame_id="fid-"+str(index),
                width=2560, height=1440, encoding="nv12", stamp_seconds=1000+index*.01,
                ros_now_seconds=1000+index*.01+.02))
        headers = self.transport.sensor_snapshot()["camera_source_headers"]
        self.assertEqual(len(headers), 100)
        self.assertEqual(headers[0]["frame_id"], "fid-5")
        self.assertEqual(headers[-1]["sequence"], 105)
        self.assertAlmostEqual(headers[-1]["captured_mono"], self.clock.value-.02)
        self.assertFalse(headers[-1]["image_data_accessed"])
        self.assertNotIn("data", headers[-1])
        headers[-1]["frame_id"] = "changed"
        self.assertEqual(self.transport.sensor_snapshot()["camera_source_headers"][-1]["frame_id"], "fid-104")

    def test_lightweight_calibration_snapshot_omits_histories_and_tf_queries(self):
        self.transport.observe_scan([1, 2, 3], frame_id="laser_frame", angle_min=-1,
            angle_increment=1, range_min=.01, range_max=15, stamp_seconds=1000,
            ros_now_seconds=1000)
        self.vehicle()
        lookups_before = list(self.transport.backend.lookups)

        result = self.transport.sensor_snapshot(include_transforms=False, include_histories=False)

        self.assertEqual(self.transport.backend.lookups, lookups_before)
        self.assertEqual(result["transforms"], {})
        self.assertNotIn("vehicle_history", result)
        self.assertNotIn("camera_source_headers", result)
        self.assertEqual(result["snapshot_scope"], "current_cache_without_tf_lookup_or_histories")
        self.assertEqual(result["scan"]["ranges"], [1, 2, 3])
        self.assertEqual(result["vehicle"]["left_mileage_raw"], 100)

    def geometry_snapshot(self):
        return self.transport.sensor_snapshot(include_transforms=False,include_histories=False,
                                              include_geometry_history=True)

    def geometry_scan(self, index=0):
        return self.transport.observe_scan([1.+index/100,2.,3.],frame_id="laser_frame",
            angle_min=-1,angle_increment=1,range_min=.01,range_max=15,
            stamp_seconds=1000+index/100,ros_now_seconds=1000+index/100+.1)

    def test_geometry_histories_are_bounded_detached_and_keep_callback_timestamps(self):
        for index in range(30):
            self.clock.value=100.+index*.02
            self.transport.observe_head([index,0,-2820,0])
            self.geometry_scan(index)
        value=self.geometry_snapshot()
        heads,scans=value["head_history"],value["scan_history"]
        self.assertEqual([item["sequence"] for item in heads],list(range(15,31)))
        self.assertEqual([item["sequence"] for item in scans],list(range(23,31)))
        self.assertEqual(heads[-1]["received_mono"],100.58)
        self.assertEqual(scans[-1]["received_mono"],100.58)
        self.assertAlmostEqual(scans[-1]["captured_mono"],100.48)
        self.assertEqual(scans[-1]["header_stamp_seconds"],1000.29)
        self.assertNotIn("age_ms",heads[-1])
        self.assertNotIn("age_ms",scans[-1])
        heads[-1]["raw"][0]=-999
        scans[-1]["ranges"][0]=-999
        again=self.geometry_snapshot()
        self.assertEqual(again["head_history"][-1]["raw"][0],29)
        self.assertEqual(again["scan_history"][-1]["ranges"][0],1.29)
        self.assertEqual(again["scan"]["ranges"][0],1.29)

    def test_geometry_history_expiration_and_missing_callbacks_do_not_fill_gaps(self):
        stamps=[100.,100.15,100.55,101.,101.5]
        for stamp in stamps:
            self.clock.value=stamp
            self.transport.observe_head([0,0,-2820,0])
            self.geometry_scan()
        value=self.geometry_snapshot()
        self.assertEqual([item["received_mono"] for item in value["head_history"]],stamps)
        self.assertEqual([item["received_mono"] for item in value["scan_history"]],stamps[2:])
        self.assertAlmostEqual(value["head_history"][2]["received_mono"]-
                               value["head_history"][1]["received_mono"],.4)
        self.clock.value=103.01
        expired=self.geometry_snapshot()
        self.assertEqual(expired["head_history"],[])
        self.assertEqual(expired["scan_history"],[])
        # The latest cache remains explicitly old; history is never padded
        # from it or stamped with this snapshot's newer time.
        self.assertEqual(expired["head"]["received_mono"],101.5)
        self.transport.observe_head([0,0,-2820,0])
        fresh=self.geometry_snapshot()
        self.assertEqual([(item["sequence"],item["received_mono"]) for item in fresh["head_history"]],[(6,103.01)])
        self.assertEqual(fresh["scan_history"],[])

    def test_geometry_history_option_avoids_camera_vehicle_histories_and_tf_work(self):
        self.transport.observe_head([0,0,-2820,0])
        self.geometry_scan()
        default=self.transport.sensor_snapshot(include_transforms=False,include_histories=False)
        self.assertNotIn("head_history",default)
        self.assertNotIn("scan_history",default)
        class Uncopyable:
            def __deepcopy__(self,memo):
                raise AssertionError("Unrelated diagnostic history was copied")
        self.transport.vehicle_history.append(Uncopyable())
        self.transport.camera_source_headers.append(Uncopyable())
        before=list(self.transport.backend.lookups)
        value=self.geometry_snapshot()
        self.assertEqual(len(value["head_history"]),1)
        self.assertEqual(len(value["scan_history"]),1)
        self.assertNotIn("vehicle_history",value)
        self.assertNotIn("camera_source_headers",value)
        self.assertEqual(self.transport.backend.lookups,before)
        self.assertEqual(value["snapshot_scope"],"current_cache_with_geometry_history_without_tf_lookup")

    def test_closed_transport_does_not_accept_or_retimestamp_geometry_callbacks(self):
        self.transport.observe_head([0,0,-2820,0])
        self.geometry_scan()
        before=self.geometry_snapshot()
        self.transport.close()
        self.clock.value+=.2
        self.assertFalse(self.transport.observe_head([100,0,-2820,0]))
        self.assertFalse(self.geometry_scan(1))
        after=self.geometry_snapshot()
        self.assertEqual(after["head_history"],before["head_history"])
        self.assertEqual(after["scan_history"],before["scan_history"])
        self.assertEqual(self.transport.sequences["head"],1)
        self.assertEqual(self.transport.sequences["scan"],1)

    def test_head_feedback_scales_yaw_and_pitch_independently_and_rejects_partial(self):
        self.assertTrue(self.transport.observe_head([1234, 5, -2567, 9]))
        head = self.transport.sensor_snapshot()["head"]
        self.assertEqual(head["yaw_deg"], 12.34)
        self.assertEqual(head["pitch_deg"], -25.67)
        self.assertEqual(head["yaw_speed_raw"], 5)
        self.assertFalse(head["timestamp_valid"])
        self.assertFalse(self.transport.observe_head([100, 0]))
        self.assertEqual(self.transport.sensor_snapshot()["head"]["sequence"], 1)

    def test_business_keeps_full_session_flag_even_after_action_goal_has_ended(self):
        self.assertTrue(self.transport.observe_business({"type":"system_status", "payload":{"data":{
            "is_on_car":1, "is_on_charger":0, "is_charging":0, "in_audio_track":1, "work_mode":"audio_track"}}}))
        business=self.transport.sensor_snapshot()["business"]
        self.assertEqual(business["in_audio_track"],1)
        self.assertEqual(business["sequence"],1)
        self.assertEqual(business["received_age_ms"],0)
        self.transport.observe_business({"is_on_car":1, "in_audio_track":False})
        self.assertIs(self.transport.sensor_snapshot()["business"]["in_audio_track"],False)

    def test_business_rejects_non_object_nested_payload_without_raising(self):
        self.assertFalse(self.transport.observe_business({"type": "system_status", "payload": []}))
        self.assertFalse(self.transport.observe_business({"data": [1, 2, 3]}))
        self.assertNotIn("business", self.transport.sensor_snapshot())


class BusinessParameterPollTest(unittest.TestCase):
    def setUp(self):
        self.clock=Clock()
        self.owner=ApproachRosTransport(clock=self.clock,backend_factory=Backend)
        self.calls=[]
        self.futures=[]
        self.ready=True
        self.client=NS(service_is_ready=lambda:self.ready,call_async=self.send)
        self.poller=_BusinessParameterPoller(self.owner,self.client,lambda:NS(names=[]))

    def send(self,request):
        future=Future()
        self.calls.append(request.names)
        self.futures.append(future)
        return future

    def response(self, *, kind=2, values=None):
        values=[0,1,1,0,0,2,2] if values is None else values
        return NS(values=[NS(type=kind,integer_value=value) for value in values])

    def test_no_events_parameter_response_alone_supplies_fresh_seven_statuses(self):
        self.poller.tick()
        self.assertEqual(self.calls,[list(BUSINESS_PARAMETER_NAMES)])
        self.assertNotIn('work_mode',self.calls[0])
        self.clock.value+=.015
        self.futures[0].set_result(self.response())
        value=self.owner.sensor_snapshot()['business']
        self.assertEqual(value['source'],'business_get_parameters')
        self.assertEqual(value['is_on_car'],0)
        self.assertEqual(value['is_charging'],1)
        self.assertEqual(value['in_audio_track'],0)
        self.assertIsNone(value['work_mode'])
        self.assertIsNone(value['work_mode_source'])
        self.assertEqual(value['request_started_mono'],100.)
        self.assertEqual(value['response_received_mono'],100.015)
        self.assertAlmostEqual(value['request_latency_ms'],15.)
        self.assertAlmostEqual(value['age_ms'],15.)
        self.assertEqual(value['received_age_ms'],0)
        self.assertFalse(value['timestamp_valid'])
        self.assertEqual(self.poller.snapshot()['accepted'],1)

    def test_timeout_and_service_unavailable_never_refresh_business(self):
        self.poller.tick()
        self.clock.value+=.81
        self.poller.tick()
        self.assertNotIn('business',self.owner.sensor_snapshot())
        self.assertEqual(self.poller.snapshot()['timeouts'],1)
        self.assertTrue(self.futures[0].cancelled())
        self.clock.value+=.2
        self.ready=False
        self.poller.tick()
        self.assertEqual(len(self.calls),1)
        self.assertNotIn('business',self.owner.sensor_snapshot())

    def test_empty_wrong_count_not_set_wrong_type_and_bool_integer_are_rejected(self):
        samples=[NS(values=[]),self.response(values=[0]),self.response(kind=0),self.response(kind=3),self.response(values=[False,1,1,0,0,2,2])]
        for sample in samples:
            self.poller.tick()
            self.clock.value+=.01
            self.futures[-1].set_result(sample)
            self.assertNotIn('business',self.owner.sensor_snapshot())
            self.clock.value+=1
        self.assertEqual(self.poller.snapshot()['rejected'],len(samples))

    def test_late_old_generation_cannot_override_newer_response(self):
        self.poller.tick()
        old_token=self.poller.pending['token']
        self.clock.value+=1.01
        self.poller.tick()  # expires old future and sends a new request
        self.clock.value+=.01
        self.futures[-1].set_result(self.response(values=[1,0,0,1,0,2,2]))
        latest=self.owner.sensor_snapshot()['business']
        old=Future();old.set_result(self.response())
        self.poller._response(old_token,old)  # simulate delivery already queued before cancellation
        self.assertEqual(self.owner.sensor_snapshot()['business'],latest)
        self.assertEqual(latest['in_audio_track'],1)

    def test_recreates_stalled_client_and_rejects_its_queued_response(self):
        replacement=NS(service_is_ready=lambda:True,call_async=self.send)
        replaced=[]
        def reset(client):
            replaced.append(client)
            return replacement
        self.poller.reset_client=reset
        self.poller.tick()
        old_token=self.poller.pending['token']
        for _ in range(3):
            self.clock.value+=1.01
            self.poller.tick()
        self.assertEqual(replaced,[self.client])
        self.assertIs(self.poller.client,replacement)
        self.assertTrue(all(future.cancelled() for future in self.futures[:3]))
        self.assertNotIn('business',self.owner.sensor_snapshot())
        current_token=self.poller.pending['token']
        old=Future();old.set_result(self.response())
        self.poller._response(old_token,old)
        self.assertEqual(self.poller.pending['token'],current_token)
        self.clock.value+=.01
        self.futures[-1].set_result(self.response(values=[1,0,0,0,0,2,2]))
        self.assertEqual(self.owner.sensor_snapshot()['business']['is_on_car'],1)
        self.assertEqual(self.poller.snapshot()['accepted'],1)
        self.assertEqual(self.poller.snapshot()['client_recreations'],1)
        self.assertEqual(self.poller.snapshot()['consecutive_timeouts'],0)

    def test_client_recovery_is_rate_limited_when_vendor_remains_unresponsive(self):
        recovery_times=[]
        def reset(client):
            recovery_times.append(self.clock())
            return NS(service_is_ready=lambda:True,call_async=self.send)
        self.poller.reset_client=reset
        self.poller.tick()
        for _ in range(12):
            self.clock.value+=1.01
            self.poller.tick()
        self.assertEqual(len(recovery_times),1)
        self.assertNotIn('business',self.owner.sensor_snapshot())
        self.clock.value+=1.01
        self.poller.tick()
        self.assertEqual(len(recovery_times),2)
        self.assertGreaterEqual(recovery_times[1]-recovery_times[0],10.)
        self.poller.close()
        self.clock.value+=20
        self.poller.tick()
        self.assertEqual(len(recovery_times),2)

    def test_response_after_deadline_without_tick_and_close_are_not_fresh(self):
        self.poller.tick()
        self.clock.value+=.9
        self.futures[0].set_result(self.response())
        self.assertNotIn('business',self.owner.sensor_snapshot())
        self.clock.value+=.2
        self.poller.tick()
        token=self.poller.pending['token']
        self.poller.close()
        old=Future();old.set_result(self.response())
        self.poller._response(token,old)
        self.assertNotIn('business',self.owner.sensor_snapshot())

    def test_newer_event_wins_over_already_inflight_query_and_work_mode_retains_event_source(self):
        self.poller.tick()
        self.clock.value+=.01
        self.owner.observe_business({'is_on_car':1,'in_audio_track':1,'work_mode':'audio_track'})
        self.clock.value+=.01
        self.futures[0].set_result(self.response())
        self.assertEqual(self.owner.sensor_snapshot()['business']['in_audio_track'],1)
        self.assertEqual(self.owner.sensor_snapshot()['business']['source'],'business_event')
        self.clock.value+=1
        self.poller.tick();self.clock.value+=.01
        self.futures[-1].set_result(self.response())
        snapshot=self.owner.sensor_snapshot()
        self.assertIsNone(snapshot['business']['work_mode'])
        self.assertEqual(snapshot['business_event']['work_mode'],'audio_track')
        self.assertGreater(snapshot['business_event']['received_age_ms'],1000)

    def test_failed_query_does_not_reset_age_of_prior_valid_business_and_rate_is_one_hertz(self):
        self.poller.tick();self.clock.value+=.01
        self.futures[0].set_result(self.response())
        self.clock.value+=.5
        self.poller.tick()
        self.assertEqual(len(self.calls),1)
        self.clock.value+=.5
        self.poller.tick();self.clock.value+=.01
        self.futures[-1].set_exception(RuntimeError('ROS read failed'))
        self.assertEqual(len(self.calls),2)
        self.assertGreater(self.owner.sensor_snapshot()['business']['received_age_ms'],1000)
        self.assertEqual(self.poller.snapshot()['accepted'],1)

    def delayed_response(self, action):
        self.poller.tick()
        self.clock.value+=.01
        reached=threading.Event()
        original=self.owner.observe_business_parameters
        def observed(*args,**kwargs):
            reached.set()
            return original(*args,**kwargs)
        self.owner.observe_business_parameters=observed
        with self.owner.lock:
            worker=threading.Thread(target=lambda:self.futures[0].set_result(self.response()))
            worker.start()
            self.assertTrue(reached.wait(1),'Response callback did not reach locked owner')
            action()
        worker.join(1)
        self.assertFalse(worker.is_alive())

    def test_close_while_valid_response_waits_for_owner_lock_never_writes_cache(self):
        self.delayed_response(self.owner.close)
        self.assertTrue(self.owner.closed)
        self.assertNotIn('business',self.owner.sensor_snapshot())
        self.assertEqual(self.poller.snapshot()['accepted'],0)

    def test_deadline_elapsed_while_response_waits_for_owner_lock_never_refreshes(self):
        self.delayed_response(lambda:setattr(self.clock,'value',105.))
        self.assertNotIn('business',self.owner.sensor_snapshot())
        self.assertEqual(self.poller.snapshot()['accepted'],0)

    def test_lock_delay_inside_deadline_preserves_actual_response_receipt_age(self):
        self.delayed_response(lambda:setattr(self.clock,'value',100.2))
        value=self.owner.sensor_snapshot()['business']
        self.assertEqual(value['received_mono'],100.01)
        self.assertAlmostEqual(value['received_age_ms'],190.)
        self.assertAlmostEqual(value['age_ms'],200.)


class LidarRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.clock=Clock()
        self.owner=ApproachRosTransport(clock=self.clock,backend_factory=Backend)
        self.futures=[]
        self.ready=True
        self.client=NS(service_is_ready=lambda:self.ready,call_async=self.send)
        self.recovery=_LidarRecovery(self.owner,self.client,lambda:NS(),
            stale_seconds=.8,retry_seconds=5,timeout_seconds=2,startup_grace_seconds=0)
        self.addCleanup(self.recovery.close)

    def send(self,_request):
        future=Future();self.futures.append(future);return future

    def test_stale_or_missing_scan_triggers_vendor_service_and_fresh_scan_suppresses_retry(self):
        self.recovery.tick()
        self.assertEqual(len(self.futures),1)
        self.futures[0].set_result(NS(success=True,message='enabled'))
        self.assertEqual(self.recovery.snapshot()['accepted'],1)
        self.clock.value+=5
        self.owner.observe_scan([1,2,3],frame_id='laser',angle_min=-1,angle_increment=1,
            range_min=.01,range_max=10,stamp_seconds=1000,ros_now_seconds=1000)
        self.recovery.tick()
        self.assertEqual(len(self.futures),1)
        self.assertTrue(self.recovery.snapshot()['scan_fresh'])
        self.clock.value+=1
        self.recovery.tick()
        self.assertEqual(len(self.futures),2)

    def test_timeout_rejection_and_service_absence_are_reported_without_overlap(self):
        self.recovery.tick();self.recovery.tick()
        self.assertEqual(len(self.futures),1)
        self.clock.value+=2.1
        self.recovery.tick()
        self.assertTrue(self.futures[0].cancelled())
        self.assertEqual(self.recovery.snapshot()['timeouts'],1)
        self.clock.value+=5
        self.ready=False
        self.recovery.tick()
        self.assertEqual(self.recovery.snapshot()['last_error'],'lidar_enable_service_unavailable')
        self.clock.value+=5;self.ready=True;self.recovery.tick()
        self.futures[-1].set_result(NS(success=False,message='busy'))
        self.assertEqual(self.recovery.snapshot()['rejected'],1)
        self.assertIn('busy',self.recovery.snapshot()['last_error'])


if __name__ == "__main__":
    unittest.main()
