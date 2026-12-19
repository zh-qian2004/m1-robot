"""Opt-in visual search, calibration and fusion replay hardware."""
import copy
import json
import math

from approach_replay_bridge import ROOT, ReplayBridge
from approach_perception import ApproachPerception
from head_tracking import HeadTrackingController


VISUAL_SEARCH_SCENARIOS = (
    "current_view_visual", "current_view_visual_target_changed", "current_view_visual_target_lost",
    "vendor_concurrent_visual", "vendor_concurrent_visual_target_changed",
    "vendor_concurrent_visual_stop_reset", "vendor_concurrent_visual_stop_reset_target_changed",
)


class ExternalSources:
    def __init__(self, bridge):
        self.bridge = bridge
        self.sequence = 0
        self.distance = 2.0
        self.lost = False
        self.vision = self.sensors = self.native = {}

    def frame(self):
        self.sequence += 1
        now, profile = self.bridge.clock(), self.bridge.profile
        pending = self.bridge.pending_head_pose
        if pending is not None and now >= pending["at"]:
            self.bridge.head_pitch_override = pending["pitch"]
            self.bridge.head_yaw_override = pending["yaw"]
            self.bridge.pending_head_pose = None
            if self.bridge.change_target_during_recovery:
                self.bridge.replace_search_target = True
        transforms = profile["transforms"]
        bearing = self.bridge.bearing
        instantaneous = self.bridge.scenario in ("zero_latency_receipts", "zero_latency_target_lost")
        model = profile["camera"]["horizontal_bearing_model"]
        # A fixed physical torso/foreground width occupies a wider angle as the
        # robot approaches. Keeping a fixed image angle would manufacture a
        # shrinking person and incorrectly fail close-range cluster width gates.
        half_angle = math.degrees(math.atan2(.105, self.distance)) + .3
        # A changed-target scenario represents another physical person, not
        # tracker churn for the same centered person. Keep it visibly off the
        # original call direction so the production reassociation gate rejects.
        person_offset = 20. if getattr(self.bridge, "replace_search_target", False) else 0.
        pixels = [(math.tan(math.radians(angle)) / model["robot_bearing_sign"]
                   - model["tan_intercept"]) / model["tan_slope_per_pixel"]
                  for angle in (person_offset-half_angle, person_offset+half_angle)]
        track_id = 8 if getattr(self.bridge, "replace_search_target", False) else 7
        visible = now >= self.bridge.person_visible_at
        tracks = [] if self.lost or not visible else [{
            "label": "person", "track_id": track_id, "tracking_epoch": "simulated-camera-epoch",
            "track_state": "confirmed", "missed_frames": 0, "confidence": .95,
            "bbox_normalized": {"x1": min(pixels)/960, "x2": max(pixels)/960,
                                "y1": .1, "y2": .95}}]
        self.vision = {"available": True, "stale": False, "result": {
            "tracking_epoch": "simulated-camera-epoch", "source_frame_sequence": self.sequence,
            "source_width": 960, "source_height": 544,
            "received_monotonic": now if instantaneous else now-.12,
            "source_timestamp_kind": "detector_receipt", "tracks": tracks}}
        matrix = transforms["T_base_from_lidar"]
        ranges = []
        # Manufacture raw LaserScan geometry, then let the real calibrated
        # transform, foreground clustering and temporal association consume it.
        for i in range(720):
            angle = -math.pi+i*math.pi/360
            x = matrix[0][0]*math.cos(angle)+matrix[0][1]*math.sin(angle)
            y = -(matrix[1][0]*math.cos(angle)+matrix[1][1]*math.sin(angle))
            theta = math.degrees(math.atan2(y, x))
            ranges.append(self.distance if abs((theta-bearing+180)%360-180) <=
                          math.degrees(math.atan2(.105, self.distance)) else 4.0)
        self.sensors = {
            "scan": {"frame_id": transforms["lidar_frame"], "angle_min": -math.pi,
                     "angle_increment": math.pi/360, "range_min": .05, "range_max": 10.,
                     "ranges": ranges, "sequence": self.sequence,
                     # Reproduce the observed uncalibrated header/receipt gap.
                     "captured_mono": now-.30 if instantaneous else now-.40,
                     "received_mono": now if instantaneous else now-.10,
                     "timestamp_valid": True, "timestamp_source": "message_header_ros_clock",
                     "age_ms": 0, "valid_count": len(ranges)},
            "head": {"yaw_deg": (bearing+transforms["head_reference"]["yaw_deg"]
                                 if self.bridge.head_yaw_override is None else self.bridge.head_yaw_override),
                     "pitch_deg": (transforms["head_reference"]["pitch_deg"]
                                   if self.bridge.head_pitch_override is None else self.bridge.head_pitch_override),
                     "received_mono": now, "sequence": self.sequence},
            "business": {"received_age_ms": 0, "is_on_car": 1, "is_on_charger": 0, "is_charging": 0},
            "vehicle": {"received_age_ms": 0, "sequence": self.sequence,
                        "left_speed_raw": 0, "right_speed_raw": 0, "left_fault": 0, "right_fault": 0},
            "odometry": {"timestamp_valid": True, "age_ms": 0, "sequence": self.sequence,
                         "frame_id": "odom_combined", "position": [2.0-self.distance, 0, 0]},
        }
        mapping = self.bridge.config.get("development_native_target", {})
        native_angle = bearing + person_offset
        if mapping.get("angle_reference") == "head":
            native_angle -= self.sensors["head"]["yaw_deg"] - mapping.get("head_yaw_zero_deg", 0.)
        self.native = {"valid": not self.lost and self.bridge.scenario != "native_missing",
                       "source": "vendor_visual_person", "age_ms": 0,
                       "raw": {"angle": native_angle, "distance": self.distance},
                       "azimuth_deg": native_angle, "distance_m": self.distance, "frame": "base_link"}

    def latest_tracks(self):
        return 200, copy.deepcopy(self.vision)

    def snapshot(self):
        return {"valid": False, "reason": "simulated_short_command_without_doa"}

    def sensor_snapshot(self, **kwargs):
        return copy.deepcopy(self.sensors)

    def native_target(self):
        return copy.deepcopy(self.native)

    def status(self):
        return {"ros_online": True}

    def fresh_stopped(self, sequence, *, since_mono):
        confirmed = self.sequence > sequence and self.bridge.clock()-since_mono >= .5
        return {"confirmed": confirmed, "stopped": confirmed, "vehicle_sequence": self.sequence}


class Head:
    def __init__(self, bridge):
        self.bridge = bridge
        self.calls = []

    def search_once(self, timeout, vendor_timeout=6, cancelled=None):
        started = self.bridge.clock()
        self.calls.append({"action": "HeadOnly.search", "timeout": timeout})
        # Six virtual seconds, with no wall-clock wait or hardware action.
        self.bridge.frames(60)
        found = self.bridge.scenario != "head_not_found"
        result = {"completed": True, "person_observed": found, "feedback": 5 if found else 6,
                "stop_confirmed": True, "started_mono": started,
                "completed_mono": self.bridge.clock(),
                "head_after": {"yaw": self.bridge.sources.sensors["head"]["yaw_deg"]}}
        if self.bridge.scenario in ("bounded_sweep", "bounded_sweep_target_changed"):
            self.bridge.frames(35)
            frame = self.bridge.sources.vision["result"]
            head = self.bridge.sources.sensors["head"]
            result.update(feedback=6, evidence_source="bounded_head_sweep",
                completed_mono=self.bridge.clock(), sweep={"person_observed": True,
                    "visual_evidence": {"track_id": 7, "tracking_epoch": frame["tracking_epoch"],
                        "source_frame_sequence": frame["source_frame_sequence"],
                        "received_monotonic": frame["received_monotonic"],
                        "head_yaw_deg": head["yaw_deg"], "head_pitch_deg": head["pitch_deg"],
                        "head_settled_mono": self.bridge.clock()-.3}})
            self.bridge.replace_search_target = self.bridge.scenario == "bounded_sweep_target_changed"
        return result

    def yield_head(self, seconds):
        self.calls.append({"action": "HeadOnly.yield", "seconds": seconds})


class HeadTransport:
    """External HeadOnly Action only; search decisions stay in production code."""
    def __init__(self, head):
        self.head = head
        self.state = {"ready": True, "active": False, "owns_session": False,
                      "pending_start": False, "full_tracking_active": False,
                      "last_error": None, "stop_confirmed": True,
                      "feedback": None, "goal_id": None}

    def snapshot(self):
        return copy.deepcopy(self.state)

    def start_tracking(self, timeout, cancelled=None):
        if cancelled and cancelled():
            raise RuntimeError("simulated HeadOnly start cancelled")
        self.state.update(active=True, owns_session=True, stop_confirmed=False,
                          feedback=6, goal_id="simulated-headonly-goal")
        self.head.calls.append({"action": "HeadOnly.start", "timeout": timeout,
                                "goal_id": self.state["goal_id"]})
        # The concurrent-vision case sees a person one virtual second after
        # HeadOnly starts. Native feedback remains 6 throughout the search.
        self.head.bridge.person_visible_at = self.head.bridge.clock()+1.
        return self.snapshot()

    def stop_tracking(self, timeout):
        self.head.calls.append({"action": "HeadOnly.stop", "timeout": timeout,
                                "goal_id": self.state["goal_id"]})
        self.state.update(active=False, owns_session=False, stop_confirmed=True)
        if "_stop_reset" in self.head.bridge.scenario:
            # This is real firmware behavior observed after the first fast-path
            # deployment: stopping the Action restores its default head pitch.
            self.head.bridge.head_pitch_override = -4.21
            self.head.bridge.sources.frame()
        return self.snapshot()


class VisualSearchHead(Head):
    """Run the real search controller against virtual sensor/Action callbacks."""
    def __init__(self, bridge):
        super().__init__(bridge)
        self.transport = HeadTransport(self)
        self.search_results = []
        search = bridge.config.get("head_search", {})
        self.controller = HeadTrackingController(
            self.transport, self.observe, lambda: {}, playback_reader=lambda: False,
            head_move=self.move, search_vision=lambda: copy.deepcopy(bridge.sources.vision),
            search_pitch=search.get("pitch_command_deg", 0.),
            search_feedback_pitch=search.get("expected_feedback_pitch_deg"),
            search_feedback_pitch_tolerance_deg=search.get("feedback_pitch_tolerance_deg", .5),
            clock=bridge.clock, sleep=bridge.advance)

    def observe(self):
        head = self.bridge.sources.sensors["head"]
        return {"head_yaw": head["yaw_deg"], "head_pitch": head["pitch_deg"],
                "ages": {"head": self.bridge.clock()-head["received_mono"]}}

    def move(self, **kwargs):
        self.calls.append({"action": "head_move", **{k: v for k, v in kwargs.items() if k != "cancelled"}})
        if "_stop_reset" not in self.bridge.scenario:
            raise AssertionError("visual fast-path replay should not need a head move")
        if kwargs.get("cancelled") and kwargs["cancelled"]():
            raise RuntimeError("simulated head correction cancelled")
        if sum(row["action"] == "head_move" for row in self.calls) != 1:
            raise AssertionError("post-stop correction may command only one pose")
        if self.transport.snapshot()["active"]:
            raise AssertionError("post-stop correction preceded native stop")
        expected_yaw = self.bridge.bearing+self.bridge.profile["transforms"]["head_reference"]["yaw_deg"]
        if abs(kwargs["yaw"]-expected_yaw) > .001 or kwargs["pitch"] != self.controller.search_pitch:
            raise AssertionError("post-stop correction changed the selected person's viewing direction")
        # A command ACK is not a pose receipt. Feedback changes only when the
        # virtual hardware clock advances through the movement duration.
        self.bridge.pending_head_pose = {"at": self.bridge.clock()+.6,
            "yaw": kwargs["yaw"], "pitch": self.controller.search_feedback_pitch}
        return {"accepted": True, "submitted": True,
                "yaw_deg": kwargs["yaw"], "pitch_command_deg": kwargs["pitch"]}

    def search_once(self, timeout, vendor_timeout=6, cancelled=None):
        started = self.bridge.clock()
        result = self.controller.search_once(timeout, vendor_timeout=vendor_timeout,
            cancelled=cancelled)
        self.search_results.append({"simulated_duration_ms": round((self.bridge.clock()-started)*1000, 1),
                                    "result": copy.deepcopy(result)})
        self.bridge.replace_search_target = self.bridge.scenario.endswith("_target_changed")
        return result


class ExperimentalReplayBridge(ReplayBridge):
    def _configure(self, perception_mode):
        scenario = self.scenario
        if scenario not in ("arrival", "native_missing", "target_lost", "head_not_found", "zero_latency_receipts", "zero_latency_target_lost",
                            "bounded_sweep", "bounded_sweep_target_changed", *VISUAL_SEARCH_SCENARIOS):
            raise ValueError("unknown replay scenario")
        self.head_pitch_override = self.head_yaw_override = self.pending_head_pose = None
        self.change_target_during_recovery = False
        self.person_visible_at = float("inf") if scenario.startswith("vendor_concurrent_visual") else float("-inf")
        if perception_mode:
            self.config["development_motion"]["perception_mode"] = perception_mode
        self.profile = json.loads((ROOT / "data/approach-calibration.json").read_text(encoding="utf-8"))
        self.sources = ExternalSources(self)
        self.head = VisualSearchHead(self) if scenario in VISUAL_SEARCH_SCENARIOS else Head(self)
        self.perception = ApproachPerception(self.sources, self.sources, self.sources,
            self.sources.native_target, config={**self.config, "profile": self.profile}, clock=self.clock)
        # Virtual frames, never a wall-clock worker, drive replay history.
        self.perception.sample_for = lambda seconds: None
        if isinstance(self.head, VisualSearchHead):
            # Production main.py injects this exact callback. Keep the replay
            # on the calibrated centering branch rather than its legacy
            # no-callback compatibility path.
            self.head.controller.visual_aim = self.perception.visual_aim

    def advance(self, seconds):
        """Search sleep generates fresh frames; it never sleeps or moves hardware."""
        deadline = self.clock()+seconds
        while self.clock() < deadline:
            self.clock.value = min(deadline, self.clock()+.1)
            self.sources.frame()
            self.perception.poll_once()
