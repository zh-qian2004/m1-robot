"""Isolated ROS transport for observed person approach; startup never moves hardware."""
from __future__ import annotations

import copy
import json
import math
import threading
import time
import uuid
from collections import deque


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


BUSINESS_PARAMETER_NAMES = ("is_on_car", "is_on_charger", "is_charging", "in_audio_track", "is_lift", "speed_type", "stand_status")


class _BusinessParameterPoller:
    """Read-only 1 Hz query, independent deadline, no overlapping generations."""
    def __init__(self, owner, client, request_factory, timeout_seconds=.8, *, reset_client=None):
        self.owner, self.client, self.request_factory = owner, client, request_factory
        self.reset_client = reset_client
        self.clock = owner.clock
        self.timeout = timeout_seconds
        self.lock = threading.RLock()
        self.generation = 0
        self.pending = None
        self.next_request = 0.
        self.next_recovery = 0.
        self.closed = False
        self.metrics = {"requests":0, "accepted":0, "timeouts":0, "rejected":0, "late_responses":0,
                        "last_error":None, "last_request_started_mono":None, "last_response_received_mono":None,
                        "consecutive_timeouts":0, "client_recreations":0, "recovery_errors":0,
                        "last_recovery_mono":None}

    def tick(self):
        with self.lock:
            now = self.clock()
            if self.closed:
                return
            if self.pending is not None and now >= self.pending["deadline"]:
                expired = self.pending
                self.pending = None
                self.metrics["timeouts"] += 1
                self.metrics["consecutive_timeouts"] += 1
                self.metrics["last_error"] = "business_parameter_timeout"
                # This only cancels the local future; no ROS cancellation/setting is sent.
                if expired["future"] is not None:
                    expired["future"].cancel()
            if self.pending is not None or now < self.next_request:
                return
            self.next_request = now + 1.
            # A restarted vendor node can leave a discovered client unresponsive.
            # Recreate it on the executor thread, outside a response callback.
            if (self.reset_client is not None and self.metrics["consecutive_timeouts"] >= 3
                    and now >= self.next_recovery):
                self.next_recovery = now + 10.
                self.metrics["last_recovery_mono"] = now
                try:
                    self.client = self.reset_client(self.client)
                    self.metrics["client_recreations"] += 1
                    self.metrics["consecutive_timeouts"] = 0
                except Exception as exc:
                    self.metrics["recovery_errors"] += 1
                    self.metrics["last_error"] = "business_parameter_client_recovery_failed: "+str(exc)
                    return
            if not self.client.service_is_ready():
                self.metrics["last_error"] = "business_parameter_service_unavailable"
                return
            self.generation += 1
            token = self.generation
            request = self.request_factory()
            request.names = list(BUSINESS_PARAMETER_NAMES)
            self.pending = {"token":token, "started":now, "deadline":now+self.timeout, "future":None}
            self.metrics.update(requests=self.metrics["requests"]+1, last_request_started_mono=now)
            try:
                future = self.client.call_async(request)
                self.pending["future"] = future
                future.add_done_callback(lambda result:self._response(token,result))
            except Exception as exc:
                self.pending = None
                self.metrics["rejected"] += 1
                self.metrics["last_error"] = "business_parameter_request_failed: "+str(exc)

    def _response(self, token, future):
        with self.lock:
            query = self.pending
            if self.closed or query is None or query["token"] != token:
                self.metrics["late_responses"] += 1
                return
            self.pending = None
            now = self.clock()
            if not _finite(now) or now < query["started"] or now >= query["deadline"]:
                self.metrics["timeouts"] += 1
                self.metrics["consecutive_timeouts"] += 1
                self.metrics["last_error"] = "business_parameter_response_outside_deadline"
                return
            try:
                values = list(future.result().values)
                self.metrics["consecutive_timeouts"] = 0
                if len(values) != len(BUSINESS_PARAMETER_NAMES):
                    raise ValueError("expected exactly seven values")
                # The installed vendor node declares all seven as INTEGER (type=2).
                if any(type(item.type) is not int or item.type != 2 or type(item.integer_value) is not int for item in values):
                    raise ValueError("all seven values must have INTEGER parameter type")
                data = dict(zip(BUSINESS_PARAMETER_NAMES, (item.integer_value for item in values)))
                accepted = self.owner.observe_business_parameters(data, request_started_mono=query["started"],
                    response_received_mono=now, generation=token, deadline_mono=query["deadline"])
                if not accepted:
                    raise ValueError("business observation is no longer current")
                self.metrics.update(accepted=self.metrics["accepted"]+1, last_error=None, last_response_received_mono=now)
            except Exception as exc:
                self.metrics["rejected"] += 1
                self.metrics["last_error"] = "business_parameter_response_rejected: "+str(exc)

    def snapshot(self):
        with self.lock:
            return {**self.metrics, "pending":self.pending is not None, "service":"/business/get_parameters",
                    "parameter_names":list(BUSINESS_PARAMETER_NAMES), "interval_seconds":1., "timeout_seconds":self.timeout,
                    "client_recovery_enabled":self.reset_client is not None,
                    "recovery_timeout_threshold":3, "recovery_interval_seconds":10.}

    def close(self):
        with self.lock:
            self.closed = True
            pending, self.pending = self.pending, None
            if pending is not None and pending["future"] is not None:
                pending["future"].cancel()


class _LidarRecovery:
    """Idempotently ask the vendor driver to resume scans when they go stale."""
    def __init__(self, owner, client, request_factory, *, stale_seconds=.8,
                 retry_seconds=5., timeout_seconds=2., startup_grace_seconds=2.):
        self.owner, self.client, self.request_factory = owner, client, request_factory
        self.clock = owner.clock
        self.stale = max(.2, float(stale_seconds))
        self.retry = max(1., float(retry_seconds))
        self.timeout = max(.2, float(timeout_seconds))
        self.started = self.clock()
        self.grace = max(0., float(startup_grace_seconds))
        self.lock = threading.RLock()
        self.pending = None
        self.next_request = self.started + self.grace
        self.closed = False
        self.metrics = {"requests":0, "accepted":0, "timeouts":0, "rejected":0,
                        "last_error":None, "last_request_mono":None,
                        "last_response_mono":None, "last_scan_mono":None}

    def _scan_fresh(self, now):
        with self.owner.lock:
            scan = self.owner.cache.get("scan") or {}
            received = scan.get("received_mono")
        if _finite(received):
            self.metrics["last_scan_mono"] = received
        return _finite(received) and 0 <= now-received <= self.stale

    def tick(self):
        with self.lock:
            now = self.clock()
            if self.closed:
                return
            if self.pending is not None and now >= self.pending["deadline"]:
                pending, self.pending = self.pending, None
                if pending["future"] is not None:
                    pending["future"].cancel()
                self.metrics["timeouts"] += 1
                self.metrics["last_error"] = "lidar_enable_timeout"
                self.next_request = now+self.retry
            if self._scan_fresh(now):
                self.metrics["last_error"] = None
                return
            if self.pending is not None or now < self.next_request:
                return
            self.next_request = now+self.retry
            if not self.client.service_is_ready():
                self.metrics["last_error"] = "lidar_enable_service_unavailable"
                return
            request = self.request_factory()
            token = self.metrics["requests"]+1
            self.metrics.update(requests=token, last_request_mono=now)
            self.pending = {"token":token, "deadline":now+self.timeout, "future":None}
            try:
                future = self.client.call_async(request)
                self.pending["future"] = future
                future.add_done_callback(lambda result:self._response(token,result))
            except Exception as error:
                self.pending = None
                self.metrics["rejected"] += 1
                self.metrics["last_error"] = "lidar_enable_request_failed: "+str(error)

    def _response(self, token, future):
        with self.lock:
            pending = self.pending
            if self.closed or pending is None or pending["token"] != token:
                return
            self.pending = None
            now = self.clock()
            try:
                result = future.result()
                if result is None or result.success is not True:
                    raise RuntimeError(getattr(result, "message", "vendor rejected lidar enable"))
                self.metrics.update(accepted=self.metrics["accepted"]+1,
                                    last_error=None, last_response_mono=now)
            except Exception as error:
                self.metrics["rejected"] += 1
                self.metrics["last_error"] = "lidar_enable_rejected: "+str(error)

    def snapshot(self):
        with self.lock:
            now = self.clock()
            return {**self.metrics, "pending":self.pending is not None,
                    "service":"/lidar_enable", "service_type":"std_srvs/srv/Trigger",
                    "scan_fresh":self._scan_fresh(now), "stale_seconds":self.stale,
                    "retry_seconds":self.retry, "startup_grace_seconds":self.grace}

    def close(self):
        with self.lock:
            self.closed = True
            pending, self.pending = self.pending, None
            if pending is not None and pending["future"] is not None:
                pending["future"].cancel()


class ApproachTransportError(ValueError):
    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code, self.status_code = code, status_code


class ApproachRosTransport:
    def __init__(self, config=None, *, clock=time.monotonic, backend_factory=None):
        self.config = config or {}
        self.clock = clock
        self.lock = threading.RLock()
        self.camera_header_received = threading.Condition(self.lock)
        self.backend_factory = backend_factory or _RosBackend
        self.backend = None
        self.error = None
        self.closed = False
        self.cache = {}
        self.sequences = {}
        self.vehicle_history = deque(maxlen=100)
        # Preserve actual ROS callbacks between perception polls. These short
        # geometry windows are independent of the larger diagnostic histories.
        self.head_history = deque(maxlen=16)
        self.scan_history = deque(maxlen=8)
        camera_history = self.config.get("camera_header_history_size", 100)
        if not isinstance(camera_history, int) or isinstance(camera_history, bool):
            camera_history = 100
        self.camera_source_headers = deque(maxlen=max(100, min(600, camera_history)))
        self.goal = None
        self.goal_handle = None
        self.cancel_when_accepted = False

    def start(self):
        if self.backend is not None:
            return self.status()
        try:
            self.backend = self.backend_factory(self)
            self.backend.start()
            self.error = None
        except Exception as error:
            self.error = str(error)
        return self.status()

    def close(self):
        with self.lock:
            self.closed = True
            self.camera_header_received.notify_all()
        cancellation = self.cancel()
        deadline = time.monotonic() + (1 if cancellation["requested"] else 0)
        while time.monotonic() < deadline:
            with self.lock:
                if self.goal is None or self.goal["state"] in ("succeeded", "aborted", "canceled", "rejected", "failed"):
                    break
            time.sleep(.01)
        with self.lock:
            unresolved = self.goal is not None and self.goal["state"] not in ("succeeded", "aborted", "canceled", "rejected", "failed")
            if unresolved:
                self.error = "owned_navigation_cancel_unconfirmed; physical stop must be verified separately"
        if self.backend is not None:
            self.backend.close()
        return {"cancel_requested": cancellation["requested"], "cancel_unconfirmed": unresolved,
                "physical_stop_confirmed": False}

    def _stamp(self, stamp_seconds, ros_now_seconds):
        now = self.clock()
        good = (_finite(stamp_seconds) and stamp_seconds > 0 and _finite(ros_now_seconds)
                and 0 <= ros_now_seconds - stamp_seconds <= 30)
        return {"received_mono": now, "header_stamp_seconds": stamp_seconds if _finite(stamp_seconds) else None,
                "captured_mono": now - (ros_now_seconds-stamp_seconds) if good else None,
                "timestamp_valid": bool(good),
                "timestamp_source": "message_header_ros_clock" if good else "local_receipt_only",
                "timestamp_error_seconds": None,
                "timestamp_note": "Publisher header clock checked against local ROS time; acquisition/driver latency is not calibrated."}

    def _put(self, key, value):
        with self.lock:
            if self.closed:
                return False
            self.sequences[key] = self.sequences.get(key, 0) + 1
            value["sequence"] = self.sequences[key]
            self.cache[key] = value
            if key == "vehicle":
                self.vehicle_history.append(copy.deepcopy(value))
            elif key == "camera_source_header":
                self.camera_source_headers.append(copy.deepcopy(value))
                self.camera_header_received.notify_all()
            elif key in ("head", "scan"):
                history = self.head_history if key == "head" else self.scan_history
                history.append(copy.deepcopy(value))
                self._trim_geometry_history(self.clock())
        return True

    def _trim_geometry_history(self, now):
        """Caller holds self.lock; expiration never synthesizes fresh samples."""
        for history, seconds in ((self.head_history, 1.5), (self.scan_history, 1.)):
            while history and history[0]["received_mono"] < now-seconds:
                history.popleft()

    def observe_scan(self, ranges, *, frame_id, angle_min, angle_increment, range_min, range_max,
                     stamp_seconds=None, ros_now_seconds=None):
        if (not isinstance(frame_id, str) or not frame_id or not 2 <= len(ranges) <= 20000
                or not all(_finite(x) for x in (angle_min, angle_increment, range_min, range_max))
                or angle_increment <= 0 or range_min < 0 or range_max <= range_min):
            return False
        clean, positive_infinity_indices, unknown_indices = [], [], []
        for index, value in enumerate(ranges):
            if _finite(value) and range_min <= value <= range_max:
                clean.append(float(value))
            else:
                clean.append(None)
                if (isinstance(value, (int, float)) and not isinstance(value, bool)
                        and math.isinf(value) and value > 0):
                    positive_infinity_indices.append(index)
                else:
                    unknown_indices.append(index)
        return self._put("scan", {**self._stamp(stamp_seconds, ros_now_seconds), "frame_id": frame_id,
            "ranges": clean, "angle_min": float(angle_min), "angle_increment": float(angle_increment),
            "angle_max": float(angle_min + (len(clean)-1)*angle_increment), "range_min": float(range_min),
            "range_max": float(range_max), "valid_count": sum(x is not None for x in clean),
            "positive_infinity_count": len(positive_infinity_indices),
            "positive_infinity_indices": positive_infinity_indices,
            "unknown_count": len(unknown_indices), "unknown_indices": unknown_indices,
            "ray_classification": "finite_hit_vs_positive_infinity_vs_unknown",
            "positive_infinity_semantics_verified": False,
            "invalid_means": "None is not automatically clear; index lists preserve positive infinity separately from unknown rays."})

    def observe_camera(self, *, frame_id, width, height, k, d=(), distortion_model="", stamp_seconds=None, ros_now_seconds=None):
        if (not frame_id or width <= 0 or height <= 0 or len(k) != 9 or not all(_finite(x) for x in k)
                or k[0] <= 0 or k[4] <= 0 or len(d) > 16 or not all(_finite(x) for x in d)):
            return False
        return self._put("camera", {**self._stamp(stamp_seconds, ros_now_seconds), "frame_id": frame_id,
            "width": int(width), "height": int(height), "k": list(k), "d": list(d),
            "distortion_model": distortion_model, "optical_axes_verified": self.config.get("camera_optical_axes_verified") is True,
            "timestamp_note": "CameraInfo header is calibration publisher time, not proof of the detector image capture time."})

    def observe_camera_source_header(self, *, frame_id, width, height, encoding,
                                     stamp_seconds=None, ros_now_seconds=None):
        if (not isinstance(frame_id, str) or len(frame_id) > 512
                or not isinstance(encoding, str) or len(encoding) > 64
                or not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0):
            return False
        return self._put("camera_source_header", {**self._stamp(stamp_seconds, ros_now_seconds),
            "frame_id": frame_id, "width": width, "height": height, "encoding": encoding,
            "topic": self.config.get("camera_source_topic", "/camera/image_nv12"),
            "sequence_origin": "local_ROS_message_receive; frame_id retained verbatim, not assumed to be a sequence",
            "image_data_accessed": False})

    def head_sample(self, *, at_or_before=None):
        with self.lock:
            if at_or_before is None:
                return dict(self.cache.get("head") or {})
            return dict(next((sample for sample in reversed(self.head_history)
                              if sample["received_mono"] <= at_or_before), {}))

    def observe_head(self, data):
        if len(data) < 4 or not all(_finite(x) for x in data[:4]):
            return False
        return self._put("head", {**self._stamp(None, None), "yaw_deg": float(data[0])/100,
            "pitch_deg": float(data[2])/100, "yaw_speed_raw": data[1], "pitch_speed_raw": data[3],
            "raw": list(data[:4]), "topic": "/HardwareHeadPosition_topic", "angle_scale": .01})

    def observe_pose(self, *, frame_id, position, quaternion, stamp_seconds=None, ros_now_seconds=None):
        if (not frame_id or len(position) != 3 or len(quaternion) != 4
                or not all(_finite(x) for x in list(position)+list(quaternion))
                or abs(sum(x*x for x in quaternion)-1) > .05):
            return False
        return self._put("pose", {**self._stamp(stamp_seconds, ros_now_seconds), "frame_id": frame_id,
                                   "position": list(position), "quaternion": list(quaternion)})

    def observe_odometry(self, *, frame_id, child_frame_id, position, quaternion,
                         linear_velocity, angular_velocity, stamp_seconds=None, ros_now_seconds=None):
        vectors = (position, quaternion, linear_velocity, angular_velocity)
        if (not frame_id or not child_frame_id or [len(x) for x in vectors] != [3, 4, 3, 3]
                or not all(_finite(x) for vector in vectors for x in vector)
                or abs(sum(x*x for x in quaternion)-1) > .05):
            return False
        return self._put("odometry", {**self._stamp(stamp_seconds, ros_now_seconds),
            "frame_id": frame_id, "child_frame_id": child_frame_id,
            "position": list(position), "quaternion": list(quaternion),
            "linear_velocity": list(linear_velocity), "angular_velocity": list(angular_velocity),
            "position_unit": "m", "linear_velocity_unit": "m/s", "angular_velocity_unit": "rad/s",
            "units_source": "nav_msgs/Odometry ROS convention; not independently calibrated",
            "topic": self.config.get("odom_topic", "/odom_combined")})

    def observe_map(self, *, frame_id, width, height, resolution, unknown_fraction, origin=None,
                    stamp_seconds=None, ros_now_seconds=None):
        if (not frame_id or width < 2 or height < 2 or not _finite(resolution) or resolution <= 0
                or not _finite(unknown_fraction) or not 0 <= unknown_fraction <= 1):
            return False
        return self._put("map", {**self._stamp(stamp_seconds, ros_now_seconds), "frame_id": frame_id,
            "width": int(width), "height": int(height), "resolution": float(resolution),
            "unknown_fraction": float(unknown_fraction), "origin": copy.deepcopy(origin),
            "quality_verified": self.config.get("map_quality_verified") is True})

    def observe_vehicle(self, data):
        if len(data) < 8 or not all(_finite(x) for x in data):
            return False
        names = ["reserved", "left_mileage_raw", "right_mileage_raw", "left_speed_raw", "right_speed_raw",
                 "left_fault", "right_fault", "comm_status", "left_current_raw", "right_current_raw"]
        value = {name: int(data[i]) if i < len(data) else None for i, name in enumerate(names)}
        value.update(self._stamp(None, None), sequence_origin="local_ROS_message_receive", units_verified=False)
        return self._put("vehicle", value)

    def observe_business(self, payload):
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return False
        if not isinstance(payload, dict):
            return False
        nested = payload.get("payload")
        data = nested.get("data", nested) if isinstance(nested, dict) else payload.get("data", payload)
        if not isinstance(data, dict) or "is_on_car" not in data:
            return False
        value = {key: data.get(key) for key in ("is_on_car", "is_on_charger", "is_charging", "is_lift", "work_mode", "speed_type", "stand_status", "in_audio_track")}
        value.update(self._stamp(None, None), source="business_event", source_topic="/BusinessAppRpt_topic",
                     work_mode_source="business_event" if "work_mode" in data else None)
        self._put("business_event", copy.deepcopy(value))
        return self._put("business", value)

    def observe_business_parameters(self, data, *, request_started_mono, response_received_mono, generation, deadline_mono=None):
        if (set(data) != set(BUSINESS_PARAMETER_NAMES) or any(type(value) is not int for value in data.values())
                or not _finite(request_started_mono) or not _finite(response_received_mono)
                or not request_started_mono <= response_received_mono <= self.clock()+.001):
            return False
        deadline_mono=request_started_mono+.8 if deadline_mono is None else deadline_mono
        with self.lock:
            now=self.clock()
            if (self.closed or not _finite(now) or not _finite(deadline_mono)
                    or now < response_received_mono or now >= deadline_mono):
                return False
            previous = self.cache.get("business")
            if previous is not None and previous["received_mono"] > request_started_mono:
                return False
            value = {**data, "received_mono":response_received_mono, "header_stamp_seconds":None,
                "timestamp_error_seconds":None, "source":"business_get_parameters",
                "source_service":"/business/get_parameters", "work_mode":None, "work_mode_source":None,
                "request_started_mono":request_started_mono, "request_finished_mono":response_received_mono,
                "response_received_mono":response_received_mono, "request_latency_ms":(response_received_mono-request_started_mono)*1000,
                "request_generation":generation, "captured_mono":request_started_mono,
                "timestamp_source":"parameter_query_request_span", "timestamp_valid":False,
                "timestamp_note":"Vendor software parameter snapshot within the request/response interval; work_mode is not queryable and remains unknown."}
            return self._put("business", value)

    def lookup_transform(self, target_frame, source_frame, stamp_seconds):
        if not _finite(stamp_seconds) or stamp_seconds <= 0:
            return {"available": False, "reason": "capture_timestamp_required"}
        if self.backend is None:
            return {"available": False, "reason": "ros_unavailable"}
        return self.backend.lookup_transform(target_frame, source_frame, stamp_seconds)

    def collect_camera_source_header(self):
        """Enable temporary ROS receipt and wait briefly for a new frame header."""
        with self.camera_header_received:
            if self.closed or self.backend is None:
                return False
            previous = self.sequences.get("camera_source_header", 0)
        if not self.backend.request_camera_source_headers():
            return False
        with self.camera_header_received:
            self.camera_header_received.wait_for(
                lambda: self.closed or self.sequences.get("camera_source_header", 0) > previous,
                timeout=1.,
            )
            return self.sequences.get("camera_source_header", 0) > previous

    def sensor_snapshot(self, *, include_transforms=True, include_histories=True,
                        include_geometry_history=False, cache_keys=None):
        with self.lock:
            now = self.clock()
            # Select before copying. The FullPlan control loop never needs scan ranges.
            current = self.cache if cache_keys is None else {
                key: self.cache[key] for key in cache_keys if key in self.cache}
            result = copy.deepcopy(current)
            vehicle_history = copy.deepcopy(list(self.vehicle_history)) if include_histories else None
            camera_headers = copy.deepcopy(list(self.camera_source_headers)) if include_histories else None
            if include_geometry_history:
                self._trim_geometry_history(now)
                geometry_history = {
                    name:copy.deepcopy([item for item in history if now-seconds <= item["received_mono"] <= now])
                    for name,history,seconds in (("head_history",self.head_history,1.5),
                                                ("scan_history",self.scan_history,1.))}
        for item in result.values():
            item["received_age_ms"] = max(0, (now-item["received_mono"])*1000)
            captured = item.get("captured_mono")
            item["age_ms"] = max(0, (now-captured)*1000) if captured is not None else item["received_age_ms"]
        result["transforms"] = {}
        if include_transforms:
            for key, target in (("scan", "base_link"), ("camera", "base_link"), ("pose", "map")):
                item = result.get(key)
                if item is not None:
                    source = "base_link" if key == "pose" else item["frame_id"]
                    result["transforms"]["map_from_base" if key == "pose" else "base_from_"+key] = self.lookup_transform(target, source, item.get("header_stamp_seconds"))
        result["microphone_to_base_verified"] = self.config.get("microphone_to_base_verified") is True
        if include_histories:
            result["vehicle_history"] = vehicle_history
            result["camera_source_headers"] = camera_headers
        if include_geometry_history:
            result.update(geometry_history)
        result["snapshot_scope"] = (
            "current_cache_with_geometry_history_without_tf_lookup"
            if not include_transforms and not include_histories and include_geometry_history else
            "current_cache_without_tf_lookup_or_histories"
            if not include_transforms and not include_histories else "full"
        )
        result["odometry_start_policy"] = "optional before native Full start; require fresh odometry after start for travel monitoring"
        return result

    def motion_ros_online(self):
        if self.backend is None:
            return False
        online = getattr(self.backend, "motion_ros_online", None)
        return online() if online is not None else self.backend.discovery().get("ros_online") is True

    def status(self):
        discovery = self.backend.discovery() if self.backend is not None else {"ros_online": False, "nav_server_available": False}
        # Status only evaluates current readiness.  Copying bounded diagnostic
        # histories here made every preflight/status request unnecessarily
        # expensive and provided no additional readiness evidence.
        sensors = self.sensor_snapshot(include_histories=False)
        reasons = []
        if self.error or not discovery.get("ros_online"):
            reasons.append("ros_unavailable")
        if not discovery.get("nav_server_available"):
            reasons.append("navigation_action_unavailable")
        if discovery.get("navigation_lifecycle") not in ("active", 3):
            reasons.append("navigation_lifecycle_not_active")
        if self.config.get("wheel_navigation_verified") is not True:
            reasons.append("wheel_navigation_not_verified")
        business = sensors.get("business", {})
        if business.get("received_age_ms", float("inf")) > 3000:
            reasons.append("business_state_unavailable")
        if business.get("is_on_car") not in (1, True):
            reasons.append("not_on_vehicle")
        if business.get("is_on_charger") != 0 or business.get("is_charging") != 0:
            reasons.append("charging_or_charger_state_unverified")
        scan, pose, grid = (sensors.get(key, {}) for key in ("scan", "pose", "map"))
        if not scan.get("timestamp_valid") or scan.get("age_ms", float("inf")) > 700 or scan.get("valid_count", 0) == 0:
            reasons.append("scan_unavailable")
        if not sensors.get("transforms", {}).get("base_from_scan", {}).get("available"):
            reasons.append("scan_transform_unavailable")
        if not pose.get("timestamp_valid") or pose.get("age_ms", float("inf")) > 700 or pose.get("frame_id") != "map":
            reasons.append("map_pose_unavailable")
        if not grid or grid.get("frame_id") != "map" or not grid.get("quality_verified"):
            reasons.append("map_unavailable_or_quality_unverified")
        if not sensors.get("transforms", {}).get("map_from_base", {}).get("available"):
            reasons.append("map_transform_unavailable")
        with self.lock:
            goal = copy.deepcopy(self.goal)
        return {**discovery, "ready": not reasons, "blocking_reasons": reasons, "last_error": self.error,
                "wheel_navigation_verified": self.config.get("wheel_navigation_verified") is True,
                "mapping_ready": not any(x in reasons for x in ("map_pose_unavailable", "map_unavailable_or_quality_unverified", "map_transform_unavailable")),
                "camera_optical_axes_verified": self.config.get("camera_optical_axes_verified") is True,
                "microphone_to_base_verified": self.config.get("microphone_to_base_verified") is True,
                "goal": goal, "closed": self.closed}

    def navigate(self, goalmap, timeout=2, *, owner_id=None):
        if (not isinstance(goalmap, dict) or goalmap.get("frame_id", "map") != "map"
                or not all(_finite(goalmap.get(key)) for key in ("x", "y", "yaw"))):
            raise ApproachTransportError("invalid_goal", "Expected finite map-frame x, y and yaw", 422)
        status = self.status()
        if self.closed or not status["ready"]:
            raise ApproachTransportError("navigation_not_ready", ", ".join(status["blocking_reasons"]) or "transport_closed")
        with self.lock:
            if self.goal is not None and self.goal["state"] not in ("succeeded", "aborted", "canceled", "rejected", "failed"):
                raise ApproachTransportError("navigation_busy", "This transport already owns a goal")
            goal = {"id": uuid.uuid4().hex, "state": "requesting", "accepted": None,
                    "goal": copy.deepcopy(goalmap), "arrival_confirmed": False, "owner_id": owner_id}
            self.goal = goal
            self.goal_handle = None
            self.cancel_when_accepted = False
        try:
            self.backend.navigate(goalmap, goal["id"])
        except Exception as error:
            with self.lock:
                goal.update(state="failed", error=str(error))
            raise
        deadline = time.monotonic() + max(0, min(float(timeout), 2))
        while time.monotonic() < deadline:
            with self.lock:
                if goal["state"] != "requesting":
                    break
            time.sleep(.01)
        with self.lock:
            return copy.deepcopy(goal)

    def navigation_snapshot(self, owner_id):
        with self.lock:
            if self.goal is not None and self.goal.get("owner_id") == owner_id:
                return copy.deepcopy(self.goal)
            return None

    def cancel(self, *, owner_id=None):
        with self.lock:
            if (self.goal is None or (owner_id is not None and self.goal.get("owner_id") != owner_id)
                    or self.goal["state"] in ("succeeded", "aborted", "canceled", "rejected", "failed")):
                return {"requested": False, "confirmed": False, "reason": "no_owned_active_goal"}
            self.cancel_when_accepted = True
            handle = self.goal_handle
            self.goal["cancel_requested"] = True
        if handle is not None and self.backend is not None:
            self.backend.cancel(handle)
        return {"requested": True, "confirmed": False, "reason": "cancel_ack_and_physical_stop_are_separate"}

    def fresh_stopped(self, minpoststopseq, *, since_mono=None, stop_time=None):
        since = since_mono if since_mono is not None else stop_time
        now = self.clock()
        base = {"confirmed": False, "stopped": False, "reason": "feedback_unavailable", "sequence_origin": "local_ROS_message_receive"}
        if not isinstance(minpoststopseq, int) or isinstance(minpoststopseq, bool) or not _finite(since):
            return {**base, "reason": "stop_baseline_required"}
        with self.lock:
            samples = [copy.deepcopy(x) for x in self.vehicle_history if x["sequence"] > minpoststopseq and x["received_mono"] >= since]
        if not samples or now-samples[-1]["received_mono"] > .5:
            return base
        latest = samples[-1]
        base.update(vehicle_sequence=latest["sequence"], feedback_age_ms=(now-latest["received_mono"])*1000,
                    post_stop_samples=len(samples), stationary_samples=0, span_seconds=0)
        stationary = []
        previous_time = None
        for item in reversed(samples):
            if (item["left_speed_raw"] != 0 or item["right_speed_raw"] != 0
                    or item["left_fault"] != 0 or item["right_fault"] != 0
                    or item["left_mileage_raw"] != latest["left_mileage_raw"]
                    or item["right_mileage_raw"] != latest["right_mileage_raw"]
                    or (previous_time is not None and previous_time-item["received_mono"] > .35)):
                break
            stationary.append(item)
            previous_time = item["received_mono"]
        span = stationary[0]["received_mono"]-stationary[-1]["received_mono"] if stationary else 0
        confirmed = len(stationary) >= 3 and span >= .5
        return {**base, "confirmed": confirmed, "stopped": confirmed,
                "reason": None if confirmed else "continuous_stationary_feedback_not_confirmed",
                "stationary_samples": len(stationary), "span_seconds": span,
                "left_speed_raw": latest["left_speed_raw"], "right_speed_raw": latest["right_speed_raw"],
                "left_mileage_raw": latest["left_mileage_raw"], "right_mileage_raw": latest["right_mileage_raw"]}


class _RosBackend:
    """Keep wheel, head and business feedback off the geometry executor."""
    def __init__(self, owner):
        self.owner = owner
        self.config = owner.config
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.node = None
        self.feedback_node = self.feedback_executor = self.feedback_thread = None
        self.feedback_error = None
        self.context = None
        self.lifecycle = None
        self.camera_source_subscription = None
        self.camera_source_deadline = None

    def start(self):
        import rclpy
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.action import ActionClient
        from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
        from rclpy.duration import Duration
        from sensor_msgs.msg import LaserScan, CameraInfo, Image
        from geometry_msgs.msg import PoseStamped
        from nav_msgs.msg import OccupancyGrid, Odometry
        from hardware.msg import VehicleFeedback, HeadPosition
        from std_msgs.msg import String
        from navigation_msgs.action import StartToNavigation
        from lifecycle_msgs.srv import GetState
        from rcl_interfaces.srv import GetParameters
        from std_srvs.srv import Trigger
        from tf2_ros import Buffer, TransformListener
        self.rclpy, self.Goal = rclpy, StartToNavigation.Goal
        self.context = Context()
        rclpy.init(context=self.context, domain_id=int(self.config.get("domain_id", 0)))
        self.node = rclpy.create_node("dashboard_approach_"+uuid.uuid4().hex[:8], context=self.context)
        self.executor = SingleThreadedExecutor(context=self.context)
        self.executor.add_node(self.node)
        self.feedback_node = rclpy.create_node("dashboard_approach_feedback", context=self.context)
        self.feedback_executor = SingleThreadedExecutor(context=self.context)
        self.feedback_executor.add_node(self.feedback_node)
        self.buffer = Buffer(cache_time=Duration(seconds=3), node=self.node)
        self.listener = TransformListener(self.buffer, self.node, spin_thread=False)
        self.action = ActionClient(self.node, StartToNavigation, self.config.get("nav_action", "/start_to_navigation"))
        self.lifecycle_client = self.node.create_client(GetState, "/navigator_wrapper/get_state")
        self.GetState = GetState
        self.business_parameter_client = self.feedback_node.create_client(GetParameters, "/business/get_parameters")
        self.business_poller = _BusinessParameterPoller(
            self.owner, self.business_parameter_client, GetParameters.Request,
            reset_client=lambda client:self._replace_business_parameter_client(client, GetParameters))
        self.lidar_enable_client = self.node.create_client(Trigger, "/lidar_enable")
        recovery = self.config.get("lidar_recovery") or {}
        self.lidar_recovery = _LidarRecovery(
            self.owner, self.lidar_enable_client, Trigger.Request,
            stale_seconds=recovery.get("stale_seconds", .8),
            retry_seconds=recovery.get("retry_seconds", 5.),
            timeout_seconds=recovery.get("timeout_seconds", 2.),
            startup_grace_seconds=recovery.get("startup_grace_seconds", 2.))
        best = QoSProfile(depth=2, reliability=ReliabilityPolicy.BEST_EFFORT)
        latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        latched = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        def stamp(message):
            return {"stamp_seconds": message.header.stamp.sec + message.header.stamp.nanosec/1e9,
                    "ros_now_seconds": self.node.get_clock().now().nanoseconds/1e9}
        def scan(m):
            self.owner.observe_scan(list(m.ranges), frame_id=m.header.frame_id, angle_min=m.angle_min,
                angle_increment=m.angle_increment, range_min=m.range_min, range_max=m.range_max, **stamp(m))
        def camera(m):
            self.owner.observe_camera(frame_id=m.header.frame_id, width=m.width, height=m.height,
                k=list(m.k), d=list(m.d), distortion_model=m.distortion_model, **stamp(m))
        def camera_source_header(m):
            # Never inspect or copy m.data: only preserve the source identity and time.
            self.owner.observe_camera_source_header(frame_id=m.header.frame_id, width=m.width,
                height=m.height, encoding=m.encoding, **stamp(m))
        self.camera_source_spec = (Image, self.config.get("camera_source_topic", "/camera/image_nv12"),
                                   camera_source_header, best)
        def pose(m):
            p, q = m.pose.position, m.pose.orientation
            self.owner.observe_pose(frame_id=m.header.frame_id, position=[p.x,p.y,p.z], quaternion=[q.x,q.y,q.z,q.w], **stamp(m))
        def grid(m):
            data = m.data
            self.owner.observe_map(frame_id=m.header.frame_id, width=m.info.width, height=m.info.height,
                resolution=m.info.resolution, unknown_fraction=sum(x<0 for x in data)/len(data) if data else 1,
                origin={"x":m.info.origin.position.x,"y":m.info.origin.position.y,"z":m.info.origin.position.z}, **stamp(m))
        def odometry(m):
            p, q = m.pose.pose.position, m.pose.pose.orientation
            v, w = m.twist.twist.linear, m.twist.twist.angular
            self.owner.observe_odometry(frame_id=m.header.frame_id, child_frame_id=m.child_frame_id,
                position=[p.x,p.y,p.z], quaternion=[q.x,q.y,q.z,q.w],
                linear_velocity=[v.x,v.y,v.z], angular_velocity=[w.x,w.y,w.z], **stamp(m))
        self.subscriptions = [self.node.create_subscription(cls, topic, callback, qos) for cls, topic, callback, qos in (
            (LaserScan, self.config.get("scan_topic", "/HardwareLidar_topic"), scan, best),
            (CameraInfo, self.config.get("camera_info_topic", "/camera/camera_info"), camera, best),
            (PoseStamped, "/tracked_pose", pose, best), (OccupancyGrid, "/map", grid, latched),
            (Odometry, self.config.get("odom_topic", "/odom_combined"), odometry, best))]
        self.feedback_subscriptions = [
            self.feedback_node.create_subscription(VehicleFeedback, "/HardwareVehicleFeedback_topic",
                lambda m: self.owner.observe_vehicle(m.data), latest),
            self.feedback_node.create_subscription(HeadPosition, "/HardwareHeadPosition_topic",
                lambda m: self.owner.observe_head(m.data), latest),
            self.feedback_node.create_subscription(String, "/BusinessAppRpt_topic",
                lambda m: self.owner.observe_business(m.data), best),
        ]
        self.next_lifecycle = 0
        self.thread = threading.Thread(target=self._spin, name="approach-private-ros", daemon=True)
        self.feedback_thread = threading.Thread(target=self._spin_feedback, name="approach-feedback-ros", daemon=True)
        self.feedback_thread.start()
        self.thread.start()

    def _replace_business_parameter_client(self, previous, service_type):
        replacement = self.feedback_node.create_client(service_type, "/business/get_parameters")
        try:
            self.feedback_node.destroy_client(previous)
        except Exception:
            self.feedback_node.destroy_client(replacement)
            raise
        self.business_parameter_client = replacement
        return replacement

    def request_camera_source_headers(self):
        with self.lock:
            if self.stopping.is_set() or self.thread is None or not self.thread.is_alive():
                return False
            self.camera_source_deadline = self.owner.clock() + 3.
            return True

    def _update_camera_source_subscription(self):
        # Only the geometry executor creates or destroys this subscription.
        if self.camera_source_deadline is None:
            return
        if self.owner.clock() < self.camera_source_deadline:
            if self.camera_source_subscription is None:
                try:
                    self.camera_source_subscription = self.node.create_subscription(*self.camera_source_spec)
                except Exception as error:
                    self.camera_source_deadline = None
                    self.node.get_logger().warning(f"Camera source diagnostic subscription failed: {error}")
        else:
            if self.camera_source_subscription is not None:
                self.node.destroy_subscription(self.camera_source_subscription)
                self.camera_source_subscription = None
            self.camera_source_deadline = None

    def _spin(self):
        while not self.stopping.is_set():
            try:
                with self.lock:
                    self._update_camera_source_subscription()
                    self.lidar_recovery.tick()
                    if time.monotonic() >= self.next_lifecycle and self.lifecycle_client.service_is_ready():
                        self.next_lifecycle = time.monotonic()+2
                        future = self.lifecycle_client.call_async(self.GetState.Request())
                        future.add_done_callback(lambda f:setattr(self, "lifecycle", f.result().current_state.label) if f.exception() is None else None)
                    self.executor.spin_once(timeout_sec=.025)
                    self.owner.error = None
                self.stopping.wait(.002)
            except Exception as error:
                self.owner.error = str(error)
                self.stopping.wait(.1)

    def _spin_feedback(self):
        while not self.stopping.is_set() and self.context.ok():
            try:
                self.business_poller.tick()
                self.feedback_executor.spin_once(timeout_sec=.025)
                self.feedback_error = None
            except Exception as error:
                self.feedback_error = str(error)
                self.stopping.wait(.1)

    def motion_ros_online(self):
        return (self.feedback_thread is not None and self.feedback_thread.is_alive()
                and self.context.ok() and not self.stopping.is_set())

    def discovery(self):
        if self.node is None or self.feedback_node is None:
            return {"ros_online": False, "nav_server_available": False}
        with self.lock:
            return {"ros_online": not self.stopping.is_set(), "nav_server_available": self.action.server_is_ready(),
                    "navigation_lifecycle": self.lifecycle,
                    "scan_publishers": self.node.count_publishers(self.config.get("scan_topic", "/HardwareLidar_topic")),
                    "pose_publishers": self.node.count_publishers("/tracked_pose"), "map_publishers": self.node.count_publishers("/map"),
                    "camera_source_subscription_active": self.camera_source_subscription is not None,
                    "context_isolated": True, "domain_id": int(self.config.get("domain_id", 0)),
                    "motion_feedback_node": self.feedback_node.get_name(),
                    "motion_feedback_online": self.motion_ros_online(), "motion_feedback_error": self.feedback_error,
                    "business_parameter_poll": self.business_poller.snapshot(),
                    "lidar_recovery": self.lidar_recovery.snapshot()}

    def lookup_transform(self, target, source, stamp_seconds):
        from rclpy.time import Time
        try:
            with self.lock:
                stamp = Time(nanoseconds=round(stamp_seconds*1e9), clock_type=self.node.get_clock().clock_type)
                transform = self.buffer.lookup_transform(target, source, stamp)
            t, q = transform.transform.translation, transform.transform.rotation
            return {"available": True, "target_frame": target, "source_frame": source,
                    "requested_stamp_seconds": stamp_seconds, "translation": [t.x,t.y,t.z],
                    "rotation": [q.x,q.y,q.z,q.w], "exact_requested_time": True,
                    "note": "TF static transforms use publisher's latest static value; optical-axis/acquisition-time validity still requires calibration."}
        except Exception as error:
            return {"available": False, "reason": "transform_unavailable_at_capture_time", "error": str(error)}

    def navigate(self, goalmap, identifier):
        goal = self.Goal()
        goal.navigation_mode = 1
        goal.navigation_goal.header.frame_id = "map"
        goal.navigation_goal.header.stamp = self.node.get_clock().now().to_msg()
        goal.navigation_goal.pose.position.x = float(goalmap["x"])
        goal.navigation_goal.pose.position.y = float(goalmap["y"])
        goal.navigation_goal.pose.orientation.z = math.sin(goalmap["yaw"]/2)
        goal.navigation_goal.pose.orientation.w = math.cos(goalmap["yaw"]/2)
        with self.lock:
            future = self.action.send_goal_async(goal)
            future.add_done_callback(lambda f:self._goal_response(f, identifier))

    def _goal_response(self, future, identifier):
        try:
            handle = future.result()
            with self.owner.lock:
                if self.owner.goal is None or self.owner.goal["id"] != identifier:
                    return
                self.owner.goal_handle = handle
                self.owner.goal.update(accepted=handle.accepted, state="executing" if handle.accepted else "rejected")
                cancel = self.owner.cancel_when_accepted
            if handle.accepted:
                result = handle.get_result_async()
                result.add_done_callback(lambda f:self._result(f, identifier))
                if cancel:
                    self.cancel(handle)
        except Exception as error:
            with self.owner.lock:
                if self.owner.goal is not None and self.owner.goal["id"] == identifier:
                    self.owner.goal.update(state="failed", error=str(error))

    def _result(self, future, identifier):
        try:
            response = future.result()
            with self.owner.lock:
                if self.owner.goal is None or self.owner.goal["id"] != identifier:
                    return
                self.owner.goal.update(state={4:"succeeded",5:"canceled",6:"aborted"}.get(response.status,"failed"),
                    action_status=response.status, vendor_result=int(response.result.result),
                    message=str(response.result.message), arrival_confirmed=False)
        except Exception as error:
            with self.owner.lock:
                if self.owner.goal is not None and self.owner.goal["id"] == identifier:
                    self.owner.goal.update(state="failed", error=str(error))

    def cancel(self, handle):
        with self.owner.lock:
            identifier = self.owner.goal["id"] if self.owner.goal is not None else None
        with self.lock:
            future = handle.cancel_goal_async()
            def done(f):
                with self.owner.lock:
                    if self.owner.goal is not None and self.owner.goal["id"] == identifier:
                        self.owner.goal["cancel_accepted"] = bool(f.result().goals_canceling) if f.exception() is None else False
            future.add_done_callback(done)

    def close(self):
        self.stopping.set()
        if hasattr(self,"business_poller"):
            self.business_poller.close()
        if hasattr(self,"lidar_recovery"):
            self.lidar_recovery.close()
        if self.thread:
            self.thread.join(timeout=2)
        if self.feedback_thread:
            self.feedback_thread.join(timeout=2)
        if self.feedback_executor is not None:
            self.feedback_executor.shutdown(timeout_sec=1)
        if self.feedback_node is not None:
            self.feedback_node.destroy_node()
            self.feedback_node = None
        if self.node is not None:
            self.executor.remove_node(self.node)
            self.node.destroy_node()
            self.executor.shutdown(timeout_sec=1)
            self.node = None
        if self.context is not None:
            self.context.try_shutdown()
