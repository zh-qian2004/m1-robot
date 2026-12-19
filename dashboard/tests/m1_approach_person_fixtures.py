import copy
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_person import ApproachController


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


class ApproachControllerTestBase(unittest.TestCase):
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
        self.session.polar_target = lambda: polar
        self.controller = ApproachController(None, self.session, self.ros, self.motion,
                                             config=config, clock=self.clock, auto_run=False)
